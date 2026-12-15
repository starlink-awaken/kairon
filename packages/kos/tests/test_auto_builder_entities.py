"""AutoBuilder 实体类型扩展回归 — INC-20261215c。

Pattern 1/2 只产 Concept，PREDICATE_RULES 里 Person/Organization 组合永不
出现（involves/works_at/located_in 三谓词不可达）。本文件锁定新增两条规则：

  Pattern3  frontmatter author → Person，conf 0.8（直接过 0.6 准入）;
  Pattern4  组织强后缀 → Organization，conf 0.6 + 词频>=2（偶发提及不入库）;

同时锁定三条降噪行为：虚词前缀剥离（「在北京协和医院」→「北京协和医院」）、
泛指前缀拒绝（「这家医院」不入库）、虚词前缀剥离后不足 4 字丢弃。
"""

from kos.ontology.auto_builder import AutoBuilder


def _doc(body: str, title: str = "复查记录") -> dict:
    return {"doc_id": "d-test", "title": title, "body": body, "zone": "personal"}


def _builder() -> AutoBuilder:
    # db_path 指向不存在路径即可：_extract_entities 不触库
    return AutoBuilder(db_path="/tmp/auto-builder-no-db.sqlite")


def _entities(body: str, title: str = "复查记录") -> dict[str, dict]:
    ents = _builder()._extract_entities(_doc(body, title))
    return {e["entity_id"]: e for e in ents}


# ── Pattern3: frontmatter author → Person ───────────────────────────
def test_frontmatter_author_becomes_person():
    ents = _entities("---\nauthor: 张三\n---\n随访结论正常。")
    assert "P:张三" in ents
    assert ents["P:张三"]["type"] == "Person"
    assert ents["P:张三"]["confidence"] == 0.8


def test_frontmatter_placeholder_author_skipped():
    ents = _entities("---\nauthor: {{AUTHOR}}\n---\n正文。")
    assert not [k for k in ents if k.startswith("P:")]


def test_frontmatter_pipeline_author_skipped():
    # 实测噪音: 自动化流水线把工具名写进 author
    ents = _entities("---\nauthor: codex-execution-controller\n---\n正文。")
    assert not [k for k in ents if k.startswith("P:")]


# ── Pattern4: 组织强后缀 + 词频门 ────────────────────────────────────
def test_org_suffix_requires_frequency_two():
    once = _entities("在北京协和医院复查一次。")
    assert not [k for k in once if k.startswith("O:")], "偶发提及（1 次）不入库"

    twice = _entities("在北京协和医院复查。北京协和医院结论：随访。")
    assert "O:北京协和医院" in twice, "剥离虚词前缀「在」后应命中"
    assert twice["O:北京协和医院"]["type"] == "Organization"
    assert twice["O:北京协和医院"]["confidence"] == 0.6


def test_org_vague_prefix_rejected():
    ents = _entities("这家医院复查。这家医院结论正常。")
    assert not [k for k in ents if k.startswith("O:")], "泛指前缀不入库"


# ── 协同: Person×Organization + 触发词 → works_at ────────────────────
def test_person_org_pair_yields_works_at():
    body = "---\nauthor: 李四\n---\n李四任职于仁济医院，仁济医院随访门诊。"
    ents = list(_entities(body).values())
    types = {e["type"] for e in ents}
    assert {"Person", "Organization"} <= types

    rels = _builder()._infer_relations(_doc(body), ents)
    preds = {r["predicate"] for r in rels}
    assert "works_at" in preds, "Person×Organization 在「任职」触发词下应出 works_at"
