from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit


MARKDOWN_LINK_PATTERN = re.compile(r'(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+[^)]*)?\)')
FILENAME_PATTERN = re.compile(r'(?<![\w.-])([\w.-]+\.md)(?![\w.-])', re.IGNORECASE)
FENCE_OPENING_PATTERN = re.compile(r'^ {0,3}(?P<fence>`{3,}|~{3,})')
FENCE_CLOSING_PATTERN = re.compile(r'^ {0,3}(?P<fence>`+|~+)[ \t]*(?:\r?\n)?$')
INLINE_CODE_PATTERN = re.compile(r'(?<!`)(`+)(?!`)(?:(?!\1).)*\1', re.DOTALL)


def _without_fenced_code(content: str) -> str:
    visible_lines = []
    fence_character = None
    fence_length = 0

    for line in content.splitlines(keepends=True):
        line_ending = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
        if fence_character is not None:
            closing_match = FENCE_CLOSING_PATTERN.match(line)
            if (
                closing_match
                and closing_match.group('fence')[0] == fence_character
                and len(closing_match.group('fence')) >= fence_length
            ):
                fence_character = None
                fence_length = 0
            visible_lines.append(line_ending)
            continue

        opening_match = FENCE_OPENING_PATTERN.match(line)
        if opening_match:
            fence = opening_match.group('fence')
            fence_character = fence[0]
            fence_length = len(fence)
            visible_lines.append(line_ending)
            continue

        visible_lines.append(line)

    return ''.join(visible_lines)


def _without_code(content: str) -> str:
    without_fenced_code = _without_fenced_code(content)
    return INLINE_CODE_PATTERN.sub('', without_fenced_code)


def scan_docs(root: Path) -> dict:
    root = Path(root)
    document_paths = sorted(path for path in root.rglob('*') if path.is_file() and path.suffix.lower() == '.md')
    documents = []
    content_groups = defaultdict(list)
    archive_names = defaultdict(list)

    for path in document_paths:
        relative_path = path.relative_to(root).as_posix()
        is_archive = 'archive' in path.relative_to(root).parts
        content_groups[hashlib.sha256(path.read_bytes()).hexdigest()].append((relative_path, is_archive))
        documents.append({
            'path': relative_path,
            'location': 'archive' if is_archive else 'active',
        })
        if is_archive:
            archive_names[path.name].append(relative_path)

    exact_duplicates = []
    for paths in content_groups.values():
        active_paths = sorted(path for path, is_archive in paths if not is_archive)
        archive_paths = sorted(path for path, is_archive in paths if is_archive)
        if active_paths and archive_paths:
            exact_duplicates.append({'paths': active_paths + archive_paths})
    exact_duplicates.sort(key=lambda group: group['paths'])

    relative_markdown_links = []
    broken_relative_links = []
    old_filename_references = []
    for path in document_paths:
        relative_path = path.relative_to(root).as_posix()
        is_archive = 'archive' in path.relative_to(root).parts
        content = path.read_text(encoding='utf-8', errors='replace')
        visible_content = _without_code(content)
        markdown_link_matches = list(MARKDOWN_LINK_PATTERN.finditer(visible_content))

        for match in markdown_link_matches:
            target = match.group(1)
            target_path = target.partition('#')[0]
            if (
                not target_path
                or target_path.startswith(('/', '\\', '#'))
                or urlsplit(target_path).scheme
            ):
                continue
            exists = (path.parent / target_path).is_file()
            reference = {'source': relative_path, 'target': target, 'exists': exists}
            relative_markdown_links.append(reference)
            if not exists:
                broken_relative_links.append({'source': relative_path, 'target': target})

        if is_archive:
            continue
        plain_content = MARKDOWN_LINK_PATTERN.sub('', visible_content)
        seen_filenames = set()

        def add_old_filename_reference(filename: str) -> None:
            if filename in seen_filenames or filename not in archive_names:
                return
            seen_filenames.add(filename)
            old_filename_references.append({
                'source': relative_path,
                'filename': filename,
                'archive_paths': sorted(archive_names[filename]),
            })

        for match in markdown_link_matches:
            target_path = match.group(1).partition('#')[0]
            linked_path = (path.parent / target_path).resolve()
            try:
                linked_relative_path = linked_path.relative_to(root.resolve())
            except ValueError:
                continue
            if 'archive' in linked_relative_path.parts:
                add_old_filename_reference(linked_path.name)

        for match in FILENAME_PATTERN.finditer(plain_content):
            add_old_filename_reference(match.group(1))

    old_filename_references.sort(key=lambda reference: (reference['source'], reference['filename']))

    return {
        'documents': documents,
        'exact_duplicates': exact_duplicates,
        'references': {
            'relative_markdown_links': relative_markdown_links,
            'broken_relative_links': broken_relative_links,
            'old_filename_references': old_filename_references,
        },
    }


def _format_text(result: dict) -> str:
    references = result['references']
    lines = [
        f"Documents: {len(result['documents'])}",
        f"Exact duplicate groups: {len(result['exact_duplicates'])}",
        f"Relative Markdown links: {len(references['relative_markdown_links'])}",
        f"Broken relative Markdown links: {len(references['broken_relative_links'])}",
        f"Old filename references: {len(references['old_filename_references'])}",
    ]
    for group in result['exact_duplicates']:
        lines.append(f"DUPLICATE: {', '.join(group['paths'])}")
    for reference in references['relative_markdown_links']:
        state = 'ok' if reference['exists'] else 'broken'
        lines.append(f"LINK ({state}): {reference['source']} -> {reference['target']}")
    for reference in references['old_filename_references']:
        lines.append(
            f"OLD FILENAME: {reference['source']} -> {reference['filename']} "
            f"({', '.join(reference['archive_paths'])})"
        )
    return '\n'.join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description='Read-only Markdown documentation integrity audit')
    parser.add_argument('--root', type=Path, required=True, help='Markdown root directory to scan')
    parser.add_argument('--format', choices=('text', 'json'), default='text', help='Output format')
    parser.add_argument(
        '--fail-on-broken-links',
        action='store_true',
        help='Exit with status 1 when broken relative Markdown links are found',
    )
    parser.add_argument(
        '--fail-on-active-duplicates',
        action='store_true',
        help='Exit with status 1 when active/archive exact duplicates are found',
    )
    arguments = parser.parse_args()
    result = scan_docs(arguments.root)
    if arguments.format == 'json':
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_format_text(result))
    if arguments.fail_on_broken_links and result['references']['broken_relative_links']:
        raise SystemExit(1)
    if arguments.fail_on_active_duplicates and result['exact_duplicates']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
