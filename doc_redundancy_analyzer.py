#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
doc_redundancy_analyzer.py
==========================
分析 docs/ 目录结构，识别并归类冗余或可删除的内容，输出合并 / 删除操作清单，
从而减少大模型智能体加载文档时的上下文干扰。

设计目标（对应需求）：
  1. 检测内容相似度，判定两个 Demo 是否重复（精确 SHA-256 + 近重复相似度）。
  2. 将可删除的“相关文档”（草稿类目录 compose / demos / superpowers / review）
     归并至 docs/archive/ 对应子目录。
  3. 确保归档目录与现有文档无重复：若某文件已在 docs/archive/ 存在同源副本，
     则将其他位置的同源文档移入归档并删除原文件（archive-wins）；但对项目文档中
     明确列为“active 权威”的文件，保留 active 副本、删除 archive 冗余副本。
  4. 输出合并与删除操作清单（manifest），默认 dry-run，不改动任何文件。

判定策略（兼顾 docs/README.md §5 与 docs/DOCS_COMPRESSION.md §4.1/§7）：
  - 精确重复（SHA-256 相等）：active 文件在 docs/archive/ 存在同名镜像。
      * 若该 active 文件属于 ACTIVE_CANONICAL（项目明确保留的 active 权威）→ 删除 archive 镜像。
      * 否则 → 删除 active 副本（archive-wins，符合需求 #3）。
  - 分歧副本（同名镜像但内容不同）：
      * 属于草稿根目录 → 将 active 同步进 archive 并删除 active（草稿归并）。
      * 属于 ACTIVE_CANONICAL → 删除 archive 镜像（active 为准）。
      * 其它 → 标记为 REVIEW，交由人工确认，不自动处理。
  - 无镜像的草稿目录文件 → 移入 docs/archive/ 对应子目录（草稿归并）。
  - 近重复：对 demos / mockups 下的 HTML 原型做两两相似度比较，超阈值则报告，
    并建议删除 active 侧副本（保留 archive 侧）。

用法：
  python doc_redundancy_analyzer.py                      # dry-run，扫描当前目录下的 docs/
  python doc_redundancy_analyzer.py --docs-root docs --manifest out.json
  python doc_redundancy_analyzer.py --apply             # 真正执行合并 / 删除（危险，需谨慎）
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime

# --------------------------------------------------------------------------- #
# 配置区：可按项目需要修改
# --------------------------------------------------------------------------- #
ARCHIVE_DIRNAME = "archive"

# “相关文档 / 草稿”根目录：其内容整体归并进 docs/archive/<同名子目录>
DRAFT_ROOTS = ["compose", "demos", "superpowers", "review"]

# 用于近重复检测的 Demo 类目录（HTML 原型）
DEMO_DIRS = {"demos", "mockups"}

# 项目文档中明确保留为 active 权威的文件（相对 docs/ 的路径）。
# 当这些文件在 archive 中存在同源副本时，保留 active、删除 archive 副本。
# 依据：docs/README.md §2-§3 与 docs/DOCS_COMPRESSION.md §3/§4.1/§7。
ACTIVE_CANONICAL = {
    "README.md",
    "DOCS_COMPRESSION.md",
    "tool-management.md",
    # specs 权威（依据 docs/README.md §2-§3 明确列出的 active 权威）
    "specs/01-system-overview.md",
    "specs/03-diagnosis-center.md",
    "specs/06-data-model.md",
    "specs/07-api-design.md",
    "specs/08-frontend-design.md",
    "specs/09-security-audit.md",
    "specs/12-skill-registry-workflow-engine-gateway.md",
    "specs/13-maintainability-design.md",
    "specs/14-performance-design.md",
    "specs/15-intelligent-diagnosis-agent-platform.md",
    "specs/16b-tunnel-portforward-conflict-resolution.md",
    # plans 权威
    "plans/00-implementation-master-plan.md",
    "plans/11-intelligent-diagnosis-platform-roadmap.md",
    "plans/13-maintainability-plan.md",
    "plans/14-performance-plan.md",
    # references 权威
    "references/database-schema.md",
    "references/database-migration-guide.md",
    "references/arthas-commands.md",
    "references/deployment-guide.md",
    "references/agentscope-2.0.4.post1-runtime-contract.md",
}

# 近重复相似度阈值（difflib SequenceMatcher.ratio，0~1）
NEAR_DUP_THRESHOLD = 0.85

# 不参与扫描 / 输出的文件（脚本自身产物、临时文件等）
SKIP_NAMES = {"doc_redundancy_manifest.json"}


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_text(data: bytes) -> str:
    """归一化文本：去 HTML 注释、转小写、折叠空白，用于公平比较。"""
    try:
        s = data.decode("utf-8", errors="replace")
    except Exception:
        return ""
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = s.lower()
    s = re.sub(r"\s+", " ", s)
    return s


def content_hash(data: bytes) -> str:
    """内容一致性哈希：忽略换行符风格（CRLF/LF）与行尾空白差异，
    仅用于判断‘内容是否相同’，避免仅因行尾差异把同源文件误判为分歧。"""
    try:
        s = data.decode("utf-8", errors="replace")
    except Exception:
        s = ""
    lines = [ln.rstrip() for ln in s.splitlines()]
    norm = "\n".join(lines)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def similarity(a: bytes, b: bytes) -> float:
    return __import__("difflib").SequenceMatcher(
        None, normalize_text(a), normalize_text(b)
    ).ratio()


def collect_files(docs_root):
    """返回 (active_files, archive_map)。
    active_files: list[(abspath, rel)]
    archive_map: {rel_under_archive: abspath}
    """
    active_files = []
    archive_map = {}
    for dirpath, dirnames, filenames in os.walk(docs_root):
        for fn in filenames:
            if fn in SKIP_NAMES:
                continue
            abspath = os.path.join(dirpath, fn)
            rel = os.path.relpath(abspath, docs_root)
            parts = rel.split(os.sep)
            if parts[0] == ARCHIVE_DIRNAME:
                archive_map[rel] = abspath
            else:
                active_files.append((abspath, rel))
    return active_files, archive_map


def is_under(rel, roots):
    parts = rel.split(os.sep)
    return parts[0] in roots


# --------------------------------------------------------------------------- #
# 核心分析
# --------------------------------------------------------------------------- #
def analyze(docs_root, review_mode="review"):
    active_files, archive_map = collect_files(docs_root)

    raw_cache = {}
    content_cache = {}

    def get_both(abspath):
        if abspath not in raw_cache:
            data = open(abspath, "rb").read()
            raw_cache[abspath] = sha256_of(abspath)
            content_cache[abspath] = content_hash(data)
        return raw_cache[abspath], content_cache[abspath]

    operations = []          # 待执行操作
    exact_dup_groups = 0
    handled_active = set()   # 已被操作处理的 active rel，避免近重复重复处理

    # 阈值：内容哈希不同但相似度极高，仍视为内容一致，自动处置
    NEAR_IDENTICAL = 0.999

    for abspath, rel in active_files:
        sha, ch = get_both(abspath)
        rel_key = rel.replace(os.sep, "/")  # 统一为正斜杠，便于与配置集比较
        mirror_rel = os.path.join(ARCHIVE_DIRNAME, rel)  # docs/archive/<rel>
        mirror_path = archive_map.get(mirror_rel)

        if mirror_path is None:
            # 无归档镜像
            if is_under(rel, DRAFT_ROOTS):
                target = os.path.join(docs_root, mirror_rel)
                operations.append({
                    "op": "MOVE",
                    "source": rel,
                    "target": mirror_rel,
                    "sha256": sha,
                    "reason": "草稿归并：无归档副本，整体移入 archive",
                    "policy": "draft-consolidation",
                })
                handled_active.add(rel)
            # 非草稿且无镜像：保留
            continue

        mirror_sha, mirror_ch = get_both(mirror_path)
        same_content = (ch == mirror_ch) or (
            similarity(open(abspath, "rb").read(), open(mirror_path, "rb").read())
            >= NEAR_IDENTICAL
        )

        if same_content:
            exact_dup_groups += 1
            if rel_key in ACTIVE_CANONICAL:
                operations.append({
                    "op": "DELETE",
                    "source": mirror_rel,
                    "target": None,
                    "sha256": mirror_sha,
                    "reason": "精确重复且 active 为项目权威，删除 archive 冗余镜像",
                    "policy": "active-canonical-wins",
                })
            else:
                operations.append({
                    "op": "DELETE",
                    "source": rel,
                    "target": None,
                    "sha256": sha,
                    "reason": "精确重复已存在于 archive，删除 active 副本（archive-wins）",
                    "policy": "archive-wins",
                })
            handled_active.add(rel)
        else:
            # 同名镜像但内容分歧
            if is_under(rel, DRAFT_ROOTS):
                operations.append({
                    "op": "MOVE",
                    "source": rel,
                    "target": mirror_rel,
                    "sha256": sha,
                    "reason": "草稿分歧副本：同步 active 进 archive 并删除 active",
                    "policy": "draft-consolidation",
                })
                handled_active.add(rel)
            elif rel_key in ACTIVE_CANONICAL:
                operations.append({
                    "op": "DELETE",
                    "source": mirror_rel,
                    "target": None,
                    "sha256": mirror_sha,
                    "reason": "分歧副本且 active 为权威，删除 archive 旧镜像",
                    "policy": "active-canonical-wins",
                })
                handled_active.add(rel)
            else:
                if review_mode == "active-wins":
                    # 经人工核对：active 为更新/完整版，删除 stale archive 镜像以保住内容
                    operations.append({
                        "op": "DELETE",
                        "source": mirror_rel,
                        "target": None,
                        "sha256": mirror_sha,
                        "reason": "分歧副本经人工核对 active 为更新/完整版，删除 stale archive 镜像（review-mode=active-wins）",
                        "policy": "verified-active-wins",
                    })
                elif review_mode == "archive-wins":
                    operations.append({
                        "op": "DELETE",
                        "source": rel,
                        "target": None,
                        "sha256": sha,
                        "reason": "分歧副本按归档优先删除 active（review-mode=archive-wins）",
                        "policy": "archive-wins",
                    })
                else:
                    operations.append({
                        "op": "REVIEW",
                        "source": rel,
                        "target": mirror_rel,
                        "sha256": sha,
                        "reason": "同名镜像但内容分歧，非草稿非权威，需人工确认保留哪一侧",
                        "policy": "manual-review",
                    })
                handled_active.add(rel)

    # ---- 近重复检测（聚焦 demos / mockups 的 HTML 原型） ----
    demo_files = []
    for abspath, rel in active_files:
        parts = rel.split(os.sep)
        if (set(parts) & DEMO_DIRS) and rel.lower().endswith((".html", ".htm")):
            demo_files.append((abspath, rel))
    # 同时纳入 archive 中的 demo 文件用于比较
    for rel, abspath in archive_map.items():
        parts = rel.split(os.sep)
        if (set(parts) & DEMO_DIRS) and rel.lower().endswith((".html", ".htm")):
            demo_files.append((abspath, rel))

    near_dups = []
    for i in range(len(demo_files)):
        for j in range(i + 1, len(demo_files)):
            p1, r1 = demo_files[i]
            p2, r2 = demo_files[j]
            try:
                sim = similarity(open(p1, "rb").read(), open(p2, "rb").read())
            except Exception:
                continue
            if sim >= NEAR_DUP_THRESHOLD:
                near_dups.append({"a": r1, "b": r2, "similarity": round(sim, 4)})
                # 若其中一个是 active 且另一个是对应的 archive 镜像，且 active 尚未被处理，
                # 则建议删除 active 侧（archive-wins）
                if r1 not in handled_active and r2.startswith(ARCHIVE_DIRNAME + os.sep):
                    operations.append({
                        "op": "DELETE",
                        "source": r1,
                        "target": None,
                        "sha256": get_both(p1)[0],
                        "reason": f"近重复 Demo（相似度 {sim:.2%}），保留 archive 侧",
                        "policy": "archive-wins",
                    })
                    handled_active.add(r1)
                elif r2 not in handled_active and r1.startswith(ARCHIVE_DIRNAME + os.sep):
                    operations.append({
                        "op": "DELETE",
                        "source": r2,
                        "target": None,
                        "sha256": get_both(p2)[0],
                        "reason": f"近重复 Demo（相似度 {sim:.2%}），保留 archive 侧",
                        "policy": "archive-wins",
                    })
                    handled_active.add(r2)

    return operations, near_dups, exact_dup_groups


# --------------------------------------------------------------------------- #
# 执行 / 输出
# --------------------------------------------------------------------------- #
def apply_operations(operations, docs_root):
    for op in operations:
        if op["op"] == "DELETE":
            src = os.path.join(docs_root, op["source"])
            if os.path.exists(src):
                os.remove(src)
                print(f"  [DELETE] {op['source']}")
        elif op["op"] == "MOVE":
            src = os.path.join(docs_root, op["source"])
            dst = os.path.join(docs_root, op["target"])
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                os.remove(dst)
            os.replace(src, dst)
            print(f"  [MOVE]   {op['source']} -> {op['target']}")


def print_summary(operations, near_dups, exact_dup_groups):
    counts = {}
    for op in operations:
        counts[op["op"]] = counts.get(op["op"], 0) + 1
    print("\n==== 文档冗余分析摘要 ====")
    print(f"精确重复组数 (active<->archive 同名同 sha): {exact_dup_groups}")
    print(f"近重复 Demo 对数 (相似度>={NEAR_DUP_THRESHOLD:.0%}): {len(near_dups)}")
    print("操作统计: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "无")
    print("\n---- 操作清单 ----")
    for op in operations:
        tgt = f" -> {op['target']}" if op.get("target") else ""
        print(f"  {op['op']:7s} {op['source']}{tgt}  [{op['policy']}]")
    if near_dups:
        print("\n---- 近重复 Demo 明细 ----")
        for nd in near_dups:
            print(f"  {nd['a']}  ~=  {nd['b']}  (相似度 {nd['similarity']:.2%})")


def main():
    ap = argparse.ArgumentParser(description="分析 docs/ 冗余并输出合并/删除清单")
    ap.add_argument("--docs-root", default="docs", help="docs 目录路径（默认 ./docs）")
    ap.add_argument("--manifest", default="doc_redundancy_manifest.json",
                    help="清单输出路径")
    ap.add_argument("--apply", action="store_true",
                    help="真正执行合并/删除（默认仅 dry-run）")
    ap.add_argument("--review-mode", choices=["review", "active-wins", "archive-wins"],
                    default="review",
                    help="对内容分歧(REVIEW)项的处理：review=不自动处理；"
                         "active-wins=删除 stale archive 镜像（保住 active）；"
                         "archive-wins=删除 active 副本（归档优先）")
    args = ap.parse_args()

    docs_root = os.path.abspath(args.docs_root)
    if not os.path.isdir(docs_root):
        print(f"错误：docs 目录不存在：{docs_root}", file=sys.stderr)
        return 1

    operations, near_dups, exact_dup_groups = analyze(docs_root, review_mode=args.review_mode)

    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "docs_root": docs_root,
        "mode": "applied" if args.apply else "dry-run",
        "config": {
            "archive_dirname": ARCHIVE_DIRNAME,
            "draft_roots": DRAFT_ROOTS,
            "near_dup_threshold": NEAR_DUP_THRESHOLD,
            "active_canonical_count": len(ACTIVE_CANONICAL),
            "review_mode": args.review_mode,
        },
        "summary": {
            "exact_dup_groups": exact_dup_groups,
            "near_dup_pairs": len(near_dups),
            "operations": {},
        },
        "operations": operations,
        "near_duplicates": near_dups,
    }
    for op in operations:
        manifest["summary"]["operations"][op["op"]] = \
            manifest["summary"]["operations"].get(op["op"], 0) + 1

    with open(args.manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print_summary(operations, near_dups, exact_dup_groups)
    print(f"\n清单已写入：{args.manifest}  （模式：{manifest['mode']}）")

    if args.apply:
        print("\n==== 执行合并 / 删除 ====")
        apply_operations(operations, docs_root)
        print("完成。")
    else:
        print("（dry-run 模式：未改动任何文件。加 --apply 以真正执行。）")

    return 0


if __name__ == "__main__":
    sys.exit(main())
