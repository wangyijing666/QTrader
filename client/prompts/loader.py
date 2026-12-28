"""
提示词加载器 — 从 YAML 文件加载和管理提示词

用法:
    from client.prompts.loader import load_prompt, render_prompt

    # 加载原始文本
    prompt = load_prompt("news_analysis", "analysis_task")

    # 加载并格式化（f-string 变量替换）
    prompt = render_prompt("news_analysis", "analysis_task",
        title="新闻标题", source="财联社", stock_code="600519.SH")

技能库（spec 48）:
    from client.prompts.loader import list_skills, select_skills, load_skill, skills_catalog

    list_skills()                      # [{name, description, keywords, tools, path}]
    select_skills("茅台现在多少钱")     # ['charles-data']  ← 按 keywords 确定性路由
    load_skill("charles-data")         # 技能正文（剥离 frontmatter）
    skills_catalog()                   # 常驻目录文本（name + description + 关键工具）
"""
from pathlib import Path
from typing import Any, Optional

import yaml

_PROMPTS_DIR = Path(__file__).resolve().parent
SKILLS_DIR = _PROMPTS_DIR / "skills"

# 路由权重：命中技能名比命中关键词更可信
_NAME_SCORE = 4
_KEYWORD_SCORE = 3
_DEFAULT_SKILL_LIMIT = 2
_CATALOG_MAX_CHARS = 3000


def _load_yaml(name: str) -> dict:
    """加载 prompts/ 下的 YAML 文件"""
    path = _PROMPTS_DIR / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"提示词文件不存在: {path}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_prompt(file_name: str, key: str) -> str:
    """加载指定 YAML 文件中某个键的原始提示词文本

    参数：
        file_name: YAML 文件名（不含 .yaml 后缀）
        key: 点号分隔的键路径，如 "analysis_task" 或 "fallback.sentiment"

    返回：
        提示词文本字符串

    示例：
        prompt = load_prompt("news_analysis", "role")
        task = load_prompt("news_analysis", "analysis_task")
    """
    data = _load_yaml(file_name)
    # 支持点号路径
    parts = key.split(".")
    for part in parts:
        if isinstance(data, dict):
            data = data.get(part, "")
        else:
            return ""
    return data if isinstance(data, str) else str(data) if data else ""


def render_prompt(file_name: str, key: str, **kwargs: Any) -> str:
    """加载并格式化提示词（f-string 变量替换）

    参数：
        file_name: YAML 文件名
        key: 键路径
        **kwargs: 格式化变量

    返回：
        替换变量后的提示词文本
    """
    template = load_prompt(file_name, key)
    if not template:
        return ""
    try:
        return template.format(**kwargs)
    except KeyError as e:
        return template


# ── 技能库：frontmatter 解析 + 目录 + 确定性路由（spec 48）───────────


def _split_list(value: Any) -> list[str]:
    """frontmatter 字段 → 字符串列表（支持中英文逗号 / YAML 列表）"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        text = str(value)
        for sep in ("，", ","):
            text = text.replace(sep, "\n")
        items = text.splitlines()
    return [s.strip() for s in items if s and s.strip()]


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """解析 `---` 包裹的 YAML frontmatter

    Returns:
        (meta, body)：meta 为 dict（无 frontmatter / YAML 非法 → {}），body 为正文
    """
    if not text or not text.lstrip().startswith("---"):
        return {}, text
    stripped = text.lstrip()
    # 找到闭合分隔符（首个 --- 之后的下一个 ---）
    end = stripped.find("\n---", 3)
    if end == -1:
        return {}, text
    raw_meta = stripped[3:end]
    body = stripped[end + 4:]
    try:
        meta = yaml.safe_load(raw_meta) or {}
    except Exception:  # noqa: BLE001 — frontmatter 非法不应影响技能加载
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, body.lstrip("\n")


def list_skills(dir_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """扫描技能目录，返回技能元数据（按 name 升序）

    每个子目录下的 `SKILL.md` 为一个技能。frontmatter 缺失/非法时降级：
    `description` 取正文首个非空标题行，`keywords`/`tools` 为空 —— 技能仍可见于目录，
    但不会被 `select_skills` 命中。
    """
    base = Path(dir_path) if dir_path else SKILLS_DIR
    if not base.is_dir():
        return []

    skills: list[dict[str, Any]] = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        skill_path = entry / "SKILL.md"
        if not skill_path.is_file():
            continue
        try:
            raw = skill_path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001 — 单个技能读取失败不影响其它技能
            continue

        meta, body = parse_frontmatter(raw)
        name = str(meta.get("name") or entry.name).strip()
        description = str(meta.get("description") or "").strip()
        if not description:
            # 降级：取正文第一个非空、非标题行（或标题行本身）
            for line in body.splitlines():
                line = line.strip().lstrip("#").strip()
                if line:
                    description = line
                    break
        skills.append({
            "name": name,
            "description": description,
            "keywords": _split_list(meta.get("keywords")),
            "tools": _split_list(meta.get("tools")),
            "path": str(skill_path),
        })
    skills.sort(key=lambda s: s["name"])
    return skills


def load_skill(name: str, dir_path: Optional[Path] = None) -> str:
    """按 name 读取技能**正文**（剥离 frontmatter）；未知/非法 name → ''"""
    if not name or not isinstance(name, str):
        return ""
    if "/" in name or "\\" in name or name.startswith("."):
        return ""      # 防路径穿越
    for skill in list_skills(dir_path):
        if skill["name"] != name:
            continue
        try:
            raw = Path(skill["path"]).read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            return ""
        _, body = parse_frontmatter(raw)
        return body.strip()
    return ""


def score_skills(message: Optional[str], dir_path: Optional[Path] = None,
                 names: Optional[list[str]] = None) -> list[tuple[int, str]]:
    """按 keywords / name 打分，返回 `(score, name)` 降序列表（score>0 才入选）

    与 `select_skills` 同一套算法，供需要**分数**的调用方使用
    （spec 97 supervisor 用它计算路由置信度）。`names` 可限定只在给定技能名中评分。

    排序键为 `(score desc, name asc)`，保证结果稳定可测。
    """
    if not message:
        return []
    text = str(message).lower()
    allowed = set(names) if names else None

    scored: list[tuple[int, str]] = []
    for skill in list_skills(dir_path):
        if allowed is not None and skill["name"] not in allowed:
            continue
        score = 0
        for kw in skill["keywords"]:
            if kw.lower() in text:
                score += _KEYWORD_SCORE
        if skill["name"] and skill["name"].lower() in text:
            score += _NAME_SCORE
        if score > 0:
            scored.append((score, skill["name"]))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored


def select_skills(message: Optional[str], limit: int = _DEFAULT_SKILL_LIMIT,
                  dir_path: Optional[Path] = None) -> list[str]:
    """按用户消息确定性路由技能（spec 48 §2.2）

    仅按 `keywords`（3 分/命中）与技能 `name`（4 分/命中）打分——**不做分词与语义**，
    故结果稳定可测。命中分数 >0 者按 `(score desc, name asc)` 排序取前 `limit`。
    """
    if not message or limit <= 0:
        return []
    return [name for _, name in score_skills(message, dir_path)[:limit]]


def skills_catalog(dir_path: Optional[Path] = None) -> str:
    """常驻技能目录（name + description + 关键工具），供 system prompt 始终携带"""
    lines: list[str] = []
    for skill in list_skills(dir_path):
        line = f"- {skill['name']}: {skill['description']}"
        if skill["tools"]:
            line += f"（关键工具: {', '.join(skill['tools'])}）"
        lines.append(line)
    catalog = "\n".join(lines)
    if len(catalog) > _CATALOG_MAX_CHARS:
        catalog = catalog[:_CATALOG_MAX_CHARS]
    return catalog
