"""Bounded declaration inspection for review. Never load or execute supplied classes."""
from dataclasses import dataclass
from io import BytesIO


@dataclass(frozen=True)
class ClassShape:
    name: str
    version: tuple
    flags: int
    parent: str
    interfaces: tuple
    fields: frozenset
    methods: frozenset
    restricted: frozenset


def inspect_class(content: bytes) -> ClassShape:
    stream = BytesIO(content)

    def read(length):
        data = stream.read(length)
        if len(data) != length:
            raise ValueError("字节码不完整")
        return data

    def number(width=2):
        return int.from_bytes(read(width), "big")

    if number(4) != 0xCAFEBABE:
        raise ValueError("文件不是 Java 字节码")
    minor, major = number(), number()
    if major < 45:
        raise ValueError("无效的字节码版本")
    count = number()
    utf, classes = {}, {}
    sizes = {3: 4, 4: 4, 5: 8, 6: 8, 8: 2, 9: 4, 10: 4, 11: 4, 12: 4,
             15: 3, 16: 2, 17: 4, 18: 4, 19: 2, 20: 2}
    index = 1
    while index < count:
        tag = number(1)
        if tag == 1:
            utf[index] = read(number())
        elif tag == 7:
            classes[index] = number()
        elif tag in sizes:
            read(sizes[tag])
            if tag in (5, 6):
                index += 1
        else:
            raise ValueError("不支持的常量池类型")
        index += 1
    if index != count:
        raise ValueError("无效的常量池长度")

    decoded = {}

    def text(slot):
        if slot not in decoded:
            raw = utf.get(slot)
            if not raw or len(raw) > 8192:
                raise ValueError("无效或过长的声明")
            value = raw.decode("utf-8")
            if not value.isprintable():
                raise ValueError("声明包含控制字符")
            decoded[slot] = value
        return decoded[slot]

    def class_name(slot):
        return text(classes.get(slot))

    flags, name, parent = number(), class_name(number()), number()
    interfaces = tuple(class_name(number()) for _ in range(number()))
    restricted = set()
    budget = 100000

    def attributes(top=False):
        nonlocal budget
        for _ in range(number()):
            budget -= 1
            if budget < 0:
                raise ValueError("属性数量超出在线检查限制")
            key = text(number())
            payload = read(number(4))
            if top and key in {"NestHost", "NestMembers", "PermittedSubclasses"}:
                offset = 0 if key == "NestHost" else 2
                entries = 1 if not offset else int.from_bytes(payload[:2], "big")
                if len(payload) != offset + 2 * entries:
                    raise ValueError("无效的类关系属性")
                names = tuple(class_name(int.from_bytes(payload[i:i + 2], "big"))
                              for i in range(offset, len(payload), 2))
                restricted.add((key, names))
            if top and key == "Record":
                restricted.add((key, ()))

    def declarations():
        members = set()
        for _ in range(number()):
            access, member, descriptor = number(), text(number()), text(number())
            item = (member, descriptor, access)
            if item in members:
                raise ValueError("存在重复成员")
            members.add(item)
            attributes()
        return frozenset(members)

    fields, methods = declarations(), declarations()
    attributes(top=True)
    if stream.read(1):
        raise ValueError("字节码末尾含额外数据")
    return ClassShape(name, (major, minor), flags, class_name(parent) if parent else "",
                      interfaces, fields, methods, frozenset(restricted))


def compare_classes(candidate, original=None):
    current = inspect_class(candidate.content)
    if len(current.name) > 512:
        raise ValueError("类名过长")
    name = current.name.replace("/", ".")
    if current.name.rsplit("/", 1)[-1] + ".class" != candidate.class_file_path.name:
        raise ValueError("候选文件名与字节码中的类名不符")
    result = {"name": name, "java_release": current.version[0] - 44, "version": ".".join(map(str, current.version)),
              "field_count": len(current.fields), "method_count": len(current.methods),
              "status": "missing_original", "differences": []}
    if original is None:
        return result
    old = inspect_class(original.content)
    if old.name.rsplit("/", 1)[-1] + ".class" != original.class_file_path.name:
        raise ValueError("原版文件名与字节码中的类名不符")
    result.update(original_id=original.artifact_id, original_sha256=original.sha256,
                  original_version=".".join(map(str, old.version)))
    reasons = result["differences"]
    if ("Record", ()) in current.restricted:
        reasons.append("记录类组件未校验，请通过正式发布变更")
    if original.sha256 == candidate.sha256:
        reasons.append("字节码完全相同，无需变更")
    for key, label in (("name", "完整类名"), ("version", "字节码版本"), ("flags", "类修饰符"),
                       ("parent", "父类"), ("interfaces", "接口列表"), ("restricted", "受限类属性")):
        if getattr(old, key) != getattr(current, key):
            reasons.append(label + "不同")
    for key, label in (("fields", "字段"), ("methods", "方法")):
        previous, proposed = getattr(old, key), getattr(current, key)
        for change, members in (("移除", previous - proposed), ("新增", proposed - previous)):
            if members:
                examples = "、".join(f"{n[:80]} {d[:100]} [0x{flags:04x}]" for n, d, flags in sorted(members)[:3])
                reasons.append(f"{change}{label} {len(members)} 项 · {examples}")
    result["status"] = "blocked" if reasons else "declarations_match"
    return result
