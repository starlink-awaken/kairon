"""AutoBuilder 谓词语义化回归 — SPEC-GENESIS-ITERATION-20261215 §3（F23 双重门）。

锁定行为:
  正向: 六条映射规则各自命中（Concept×Concept discusses 默认 + part_of 词典
        升级双命中取 part_of 为强制用例）;
  词典负向: 类型组合命中但文档文本未命中触发词 → 降级 related_to;
  组合负向: 未登记组合（Person×Person 等）→ related_to 兜底;
  边界: confidence 机制 min×0.8 不变（0.45 阈值判例冻结，勿动）;
  触发词边界: 子串匹配——「大部分」命中「部分」词典，按设计记录该行为;
  方向: 按配对顺序断言（i<j 单边）;
  回归: 配对空间 n(n-1)/2 不变，无词典时 related_to 向后兼容。
"""

from kos.ontology.auto_builder import AutoBuilder


def _doc(title: str, body: str) -> dict:
    return {"doc_id": "d-test", "title": title, "body": body, "zone": "personal"}


def _ent(eid: str, etype: str, conf: float = 0.7) -> dict:
    return {"entity_id": eid, "type": etype, "label": eid, "confidence": conf}


def _builder() -> AutoBuilder:
    # db_path 指向不存在路径即可：_infer_relations 不触库
    return AutoBuilder(db_path="/tmp/auto-builder-no-db.sqlite")


def _pair(doc: dict, e1: dict, e2: dict) -> dict:
    rels = _builder()._infer_relations(doc, [e1, e2])
    assert len(rels) == 1
    return rels[0]


# ── 正向：六条映射规则 ───────────────────────────────────────────────
def test_concept_concept_discusses_default():
    doc = _doc("本体工程", "本文讨论知识图谱与检索的联动设计")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "discusses"
    assert rel["trigger"] == "讨论"


def test_concept_concept_part_of_upgrade():
    doc = _doc("子系统划分", "索引模块属于 kos 核心的一部分")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "part_of"
    assert rel["trigger"] == "属于"


def test_concept_concept_both_dicts_takes_part_of():
    """两词典都命中取 part_of——强断言须强证据（F32 修订，强制用例）。"""
    doc = _doc("架构说明", "文中讨论了分层架构，且存储层属于核心组成")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "part_of"


def test_concept_person_discusses():
    doc = _doc("人物志", "文章分析了老王在项目里的角色")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("P:laowang", "Person"))
    assert rel["predicate"] == "discusses"
    assert rel["trigger"] == "分析"


def test_concept_organization_involves():
    doc = _doc("项目年报", "该项目由工程部负责交付")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("O:eng", "Organization"))
    assert rel["predicate"] == "involves"
    assert rel["trigger"] == "负责"


def test_person_organization_works_at():
    doc = _doc("人事记录", "老王任职于工程部")
    rel = _pair(doc, _ent("P:laowang", "Person"), _ent("O:eng", "Organization"))
    assert rel["predicate"] == "works_at"
    assert rel["trigger"] == "任职"


def test_organization_location_located_in():
    doc = _doc("办公分布", "总部位于上海")
    rel = _pair(doc, _ent("O:hq", "Organization"), _ent("L:sh", "location"))
    assert rel["predicate"] == "located_in"
    assert rel["trigger"] == "位于"


# ── 词典负向：组合命中但文本未命中触发词 ─────────────────────────────
def test_concept_concept_no_dict_falls_back():
    doc = _doc("流水账", "今天天气不错，出门买了菜。")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "related_to"
    assert "trigger" not in rel


def test_person_organization_no_dict_falls_back():
    doc = _doc("名单", "老王和工程部都在这张名单上。")
    rel = _pair(doc, _ent("P:laowang", "Person"), _ent("O:eng", "Organization"))
    assert rel["predicate"] == "related_to"


# ── 组合负向：未登记组合兜底 ─────────────────────────────────────────
def test_unregistered_combo_falls_back():
    doc = _doc("任意", "文中讨论了各种关系")
    for t1, t2 in [("Person", "Person"), ("system", "Concept"),
                   ("location", "Person"), ("test", "test")]:
        rel = _pair(doc, _ent(f"{t1}:a", t1), _ent(f"{t2}:b", t2))
        assert rel["predicate"] == "related_to", f"{t1}×{t2}"


# ── 边界：confidence 机制不变 ────────────────────────────────────────
def test_confidence_min_times_08_unchanged():
    doc = _doc("架构说明", "存储层属于核心组成")
    # 0.7×0.8=0.56（原上限档）、0.6×0.8=0.48（单文档可达档，判例核心）
    assert _pair(doc, _ent("C:A", "Concept", 0.7),
                 _ent("C:B", "Concept", 0.6))["confidence"] == 0.48
    # min 取两侧较小者：0.7&0.5 → 0.5×0.8=0.4（阈值 0.45 之下会被滤，机制不变）
    assert _pair(doc, _ent("C:A", "Concept", 0.7),
                 _ent("C:B", "Concept", 0.5))["confidence"] == 0.4


# ── 触发词边界：子串匹配（记录行为）─────────────────────────────────
def test_trigger_substring_no_bare_partial():
    """「大部分」不再触发 part_of——lead 12-15 裁定移除裸「部分」词典
    （语义滥用，红队 F32 精神），该行为反转锁定。"""
    doc = _doc("综述", "本方案的大部分内容已经落地")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "related_to"
    assert "trigger" not in rel


def test_part_of_dict_all_four_triggers():
    """收紧后词典四词各锁一条：组成部分/属于/子域/下辖。"""
    cases = [
        ("架构说明", "存储层是系统的组成部分"),
        ("架构说明", "存储层属于核心模块"),
        ("域划分", "检索是其子域之一"),
        ("组织树", "华东区下辖三个站点"),
    ]
    for title, body in cases:
        rel = _pair(_doc(title, body), _ent("C:A", "Concept"), _ent("C:B", "Concept"))
        assert rel["predicate"] == "part_of", f"{body} 未命中收紧词典"


def test_trigger_in_title_counts():
    doc = _doc("模块组成部分说明", "正文没有任何触发词。")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("C:B", "Concept"))
    assert rel["predicate"] == "part_of"
    assert rel["trigger"] == "组成部分"


def test_english_text_no_crash_and_fallback():
    """本批词典全中文：纯英文文本不命中任何触发词，降级 related_to；
    同时锁 text.lower() 统一机制不因英文内容报错。"""
    doc = _doc("Notes", "This section ANALYSES the pairing logic.")
    rel = _pair(doc, _ent("C:A", "Concept"), _ent("P:x", "Person"))
    assert rel["predicate"] == "related_to"


# ── 方向：按配对顺序断言 ─────────────────────────────────────────────
def test_direction_follows_pairing_order():
    doc = _doc("人事记录", "老王任职于工程部")
    rel = _pair(doc, _ent("P:laowang", "Person"), _ent("O:eng", "Organization"))
    assert (rel["source"], rel["predicate"], rel["target"]) == (
        "P:laowang", "works_at", "O:eng")


# ── 回归：配对空间与兜底行为不变 ─────────────────────────────────────
def test_pair_space_and_fallback_regression():
    doc = _doc("无关文本", "内容与触发词无关。")
    ents = [_ent(f"C:{i}", "Concept") for i in range(5)]
    rels = _builder()._infer_relations(doc, ents)
    assert len(rels) == 5 * 4 // 2  # n(n-1)/2 配对空间不变
    assert all(r["predicate"] == "related_to" for r in rels)
    assert all(r["confidence"] == 0.7 * 0.8 for r in rels)
