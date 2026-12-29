"""Standard & virtual ingredient mapping for isolated temporary product library.

Requirement 74:
- Match raw ingredients against the formal ``catfood_standard_ingredient`` and
  ``catfood_standard_ingredient_alias`` tables (read-only; never mutates formal
  master tables or formal candidate review queues).
- For any remaining unmatched ingredient, apply deterministic coarse matching
  to synthesize a virtual standard ingredient ID (``VSTD_*``) linked to a real
  major category (``ingredient_family``) from ``catfood_standard_ingredient``
  together with an active science profile so the unified calculation engine
  succeeds in one pass without blocking the user.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pymysql

from app_config import get_mysql_config


VIRTUAL_MAPPING_VERSION = "virtual-coarse-v1"

# Regex patterns to strip additive section headers and percentages cleanly
_ADDITIVE_SECTION_RE = re.compile(
    r"(?:^|[。；;\n])\s*(?:添加剂组成|营养性添加剂|饲料添加剂|添加剂)\s*[:：].*$",
    re.S,
)
_PERCENT_RE = re.compile(r"[（(\[]?\s*(?:约|大约|大于|小于|不低于|>=|<=|≥|≤)?\s*\d+(?:\.\d+)?\s*[%％]\s*[）)\]]?")
_BRACKET_NOTE_RE = re.compile(r"[（(\[][^()（）\[\]]*[）)\]]")
_NOISE_PUNCT_RE = re.compile(r"[\s,，、;；:：·•・`'\"“”‘’~～!！?？/\\|｜_\-]+")
_STRUCTURAL_COMPOUND_RE = re.compile(r"^矿物(?:质|群).*[（(\[].*[、,，]")


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _compact_key(value: Any) -> str:
    text = _clean_text(value).lower()
    text = _PERCENT_RE.sub("", text)
    text = _NOISE_PUNCT_RE.sub("", text)
    return text


def _strip_additive_section(ingredient_text: Any) -> str:
    text = _clean_text(ingredient_text)
    if not text:
        return ""
    try:
        from vendor.feature_score_pipeline.scripts import rebuild_protein_source_aggregate as protein_aggregate

        stripped = protein_aggregate._strip_additive_section(text)
        if stripped and stripped.strip():
            return stripped.strip()
    except Exception:
        pass
    stripped = _ADDITIVE_SECTION_RE.sub("", text).strip()
    return stripped or text


def _split_raw_ingredients(ingredient_text: str) -> list[str]:
    """Split ingredient list on top-level delimiters while respecting parentheses."""
    text = _clean_text(ingredient_text)
    if not text:
        return []
    text = re.sub(
        r"^(?:原料组成|主要原料组成|主要原料|配料表|配料|成分表|成分)\s*[:：]\s*",
        "",
        text,
    )
    tokens: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "（([":
            depth += 1
            buf.append(ch)
        elif ch in "）)]":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif depth == 0 and ch in "、,，;；。\n":
            token = "".join(buf).strip()
            if token:
                tokens.append(token)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        tokens.append(tail)

    # Expand simple compound headers like "肉类及其制品(鸡肉粉、鸭肉粉)" into items
    # while keeping standalone items intact.
    expanded: list[str] = []
    for raw in tokens:
        cleaned = raw.strip(" 。；;，,、")
        if not cleaned:
            continue
        m = re.match(r"^([^（(\[]+)[（(\[]([^）)\]]+)[）)\]]\s*(.*)$", cleaned)
        if m:
            head = m.group(1).strip()
            inner = m.group(2).strip()
            if re.search(r"[、,，]", inner) and re.search(r"(?:肉类|制品|果蔬|谷物|鱼类|油脂|提取物|混合|复合|原料|冻干)", head):
                for sub in re.split(r"[、,，;；]+", inner):
                    sub = sub.strip()
                    if sub:
                        expanded.append(sub)
                continue
        expanded.append(cleaned)
    return expanded


def _strip_annotations(raw_name: str) -> str:
    text = _clean_text(raw_name)
    text = _PERCENT_RE.sub("", text)
    text = _BRACKET_NOTE_RE.sub("", text)
    text = re.sub(r"^\d+[\.、]\s*", "", text)
    return text.strip(" 、,，;；:：-+*")


def _virtual_id(category_code: str, family_code: str, normalized_name: str) -> str:
    raw_hash = hashlib.sha256(f"{category_code}:{family_code}:{normalized_name}".encode("utf-8")).hexdigest()[:8].upper()
    return f"VSTD_{category_code}_{family_code}_{raw_hash}"


def _infer_protein_form(text: str) -> str:
    if re.search(r"水解|酶解|肽", text):
        return "hydrolyzed"
    if re.search(r"分离蛋白", text):
        return "isolate"
    if re.search(r"浓缩蛋白", text):
        return "concentrate"
    if re.search(r"粉|肉粉|骨粉|脱水|干肉|肉干", text):
        return "meal"
    if re.search(r"鲜|鲜肉|生鲜", text):
        return "fresh"
    if re.search(r"冻|冷冻|冰鲜|冻干", text):
        return "frozen"
    return "other"


def _infer_animal_family(text: str) -> tuple[str, str, str]:
    """Return (ingredient_family, animal_source, family_code) aligned with catfood_standard_ingredient."""
    if re.search(r"火鸡", text):
        return "火鸡肉类", "火鸡", "TURKEY"
    if re.search(r"鸡|乌鸡|土鸡|三黄鸡|禽肉|禽类|禽粉|禽肝|家禽", text):
        return "鸡肉类", "鸡", "CHICKEN"
    if re.search(r"鸭", text):
        return "鸭肉类", "鸭", "DUCK"
    if re.search(r"磷虾|南极磷虾|贻贝|青口贝|绿唇贻贝|扇贝|蛤|虾|蟹|螺|贝", text):
        return "甲壳/贝类", "虾贝", "SHELLFISH"
    if re.search(
        r"鱼|三文鱼|鲑|鳕|鱈|鲱|沙丁|金枪|鲭|鳀|秋刀|多春|马鲛|鲽|比目|白鱼|海鱼|吞拿|鲅|带鱼|鳗|鲷|鲈|鳟|海洋蛋白",
        text,
    ):
        return "鱼类/海洋蛋白类", "鱼", "FISH"
    if re.search(r"牛|小牛", text):
        return "牛肉类", "牛", "BEEF"
    if re.search(r"羊|羔羊|绵羊|山羊", text):
        return "羊肉类", "羊", "LAMB"
    if re.search(r"兔", text):
        return "兔肉类", "兔", "RABBIT"
    if re.search(r"蛋|全蛋|蛋黄|蛋白粉|蛋粉", text):
        return "蛋类", "蛋", "EGG"
    if re.search(r"鸽|乳鸽", text):
        return "其他动物蛋白类", "鸽", "PIGEON"
    if re.search(r"鹿|麋鹿|梅花鹿", text):
        return "其他动物蛋白类", "鹿", "DEER"
    if re.search(r"猪", text):
        return "其他动物蛋白类", "猪", "PORK"
    if re.search(r"鹅", text):
        return "其他动物蛋白类", "鹅", "GOOSE"
    if re.search(r"鹌鹑", text):
        return "其他动物蛋白类", "鹌鹑", "QUAIL"
    if re.search(r"袋鼠|鸵鸟|马肉|驴肉|鳄鱼|蛙", text):
        return "其他动物蛋白类", "其他动物", "EXOTIC"
    return "其他动物蛋白类", "其他动物", "ANIMAL"


def coarse_match_virtual_ingredient(raw_name: Any) -> dict[str, Any]:
    """Deterministically map an unmatched ingredient to a virtual standard ID
    linked to a real ``catfood_standard_ingredient.ingredient_family``.
    """
    raw = _clean_text(raw_name)
    cleaned = _strip_annotations(raw) or raw
    norm = _compact_key(cleaned) or _compact_key(raw) or "unknown"

    # 1. Fats & Oils (check before meat/plant so 鸡油/鱼油/亚麻籽油 classify as fat)
    if re.search(r"(?:油脂|脂肪|鱼油|磷虾油|虾油|海豹油|藻油|鸡油|鸭油|牛油|羊油|猪油|鹅油|植物油|菜籽油|芥花油|葵花籽?油|大豆油|豆油|玉米油|椰子油|橄榄油|亚麻籽油|紫苏籽?油|月见草油|琉璃苣油|胡麻油|米糠油|核桃油|中链甘油三酯|MCT|油$)", cleaned, re.I):
        is_marine = bool(re.search(r"鱼|三文鱼|鲑|鳕|磷虾|虾|海豹|深海|海洋|海藻|微藻|藻油", cleaned))
        is_animal = is_marine or bool(re.search(r"鸡|鸭|牛|羊|猪|鹅|禽|动物|黄油|乳脂", cleaned))
        is_omega3_plant = bool(re.search(r"亚麻籽|紫苏|奇亚籽|藻油|核桃|大麻籽", cleaned))
        if is_animal and not re.search(r"藻油", cleaned):
            family = "动物油脂类"
            source_type = "animal"
            fat_source = "marine" if is_marine else "animal"
            fat_functions = ["omega3"] if is_marine else ["omega6"]
            role = "脂肪酸支持"
            fam_code = "MARINE_FAT" if is_marine else "ANIMAL_FAT"
        else:
            family = "植物油脂类"
            source_type = "plant"
            fat_source = "marine" if re.search(r"藻油", cleaned) else "plant"
            fat_functions = ["omega3"] if is_omega3_plant else ["omega6"]
            role = "脂肪酸支持" if is_omega3_plant else "脂肪供给"
            fam_code = "PLANT_FAT"
        vid = _virtual_id("FAT", fam_code, norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family=family,
            source_type=source_type,
            animal_source=None,
            primary_nutrition_role=role,
            nutrition_category="fat",
            domain_attributes={"fat_source": fat_source, "fat_functions": fat_functions},
            function_attributes={},
            confidence=0.72,
            reason=f"粗匹配油脂大类({family})",
        )

    # 2. Prebiotics (益生元/可发酵纤维类)
    if re.search(r"菊粉|菊苣|低聚果糖|果寡糖|FOS|甘露寡糖|MOS|低聚半乳糖|GOS|低聚木糖|XOS|益生元|半乳甘露聚糖|β-?葡聚糖|酵母葡聚糖", cleaned, re.I):
        vid = _virtual_id("PREB", "PREBIOTIC", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="益生元/可发酵纤维类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="益生元支持",
            nutrition_category="prebiotic",
            domain_attributes={
                "fiber_solubility": "soluble",
                "fermentability": "high",
                "prebiotic_functions": ["microbiome_feed", "scfa_support"],
            },
            function_attributes={},
            confidence=0.78,
            reason="粗匹配益生元大类(益生元/可发酵纤维类)",
        )

    # 3. Probiotics (益生菌类)
    if re.search(r"芽孢杆菌|乳杆菌|双歧杆菌|肠球菌|乳酸菌|益生菌|布拉氏酵母|酿酒酵母菌|嗜酸|干酪|植物乳|枯草|凝结", cleaned):
        vid = _virtual_id("PROB", "PROBIOTIC", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="益生菌类",
            source_type="microbial",
            animal_source=None,
            primary_nutrition_role="益生菌支持",
            nutrition_category="probiotic",
            domain_attributes={},
            function_attributes={},
            confidence=0.78,
            reason="粗匹配益生菌大类(益生菌类)",
        )

    # 4. Dietary fiber sources (纤维来源类)
    if re.search(r"纤维素?|甜菜粕|甜菜渣|车前子|洋车前子|果胶|麸皮|米糠|燕麦糠|豌豆纤维|苹果纤维|木质纤维|竹纤维|魔芋|亚麻籽粕|膳食纤维", cleaned):
        vid = _virtual_id("FIB", "FIBER", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="纤维来源类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="膳食纤维支持",
            nutrition_category="fiber",
            domain_attributes={
                "fiber_solubility": "mixed",
                "fermentability": "medium",
                "fiber_functions": ["bulk", "stool_form"],
            },
            function_attributes={},
            confidence=0.75,
            reason="粗匹配纤维大类(纤维来源类)",
        )

    # 5. Plant Proteins (豆类/植物蛋白类) - check before carbs & animal proteins
    if re.search(r"(?:豌豆|大豆|黄豆|小麦|玉米|马铃薯|大米|植物|大麻|鹰嘴豆|蚕豆|扁豆|绿豆|谷朊).{0,4}(?:蛋白|谷朊)", cleaned) or re.search(r"谷朊粉|蛋白粉(?=.*植物)", cleaned):
        form = _infer_protein_form(cleaned)
        vid = _virtual_id("PROT", "PLANT_PROT", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="豆类/植物蛋白类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="蛋白质供给",
            nutrition_category="protein",
            domain_attributes={"protein_form": form, "plant_protein_form": form},
            function_attributes={},
            is_protein=True,
            is_plant_protein=True,
            protein_form=form,
            confidence=0.75,
            reason="粗匹配植物蛋白大类(豆类/植物蛋白类)",
        )

    # 6. Minerals / Electrolytes (矿物质/电解质类) - check before amino acids so 蛋氨酸螯合锌 classifies as mineral
    if re.search(
        r"磷酸|碳酸钙|氯化钠|氯化钾|硫酸|氧化锌|氧化锰|碘酸|碘化|亚硒酸|硒酵母|螯合|蛋白锌|蛋白铁|蛋白铜|蛋白锰|乳酸钙|柠檬酸|食盐|海盐|盐$|矿物质|蒙脱石|膨润土|沸石|氯化铵|焦磷酸|三聚磷酸",
        cleaned,
    ):
        mineral_type = (
            "chelated" if re.search(r"螯合|蛋白[锌铁铜锰]|甘氨酸|蛋氨酸", cleaned)
            else "organic_salt" if re.search(r"乳酸|柠檬酸|葡萄糖酸|富马酸", cleaned)
            else "natural"
        )
        vid = _virtual_id("MIN", "MINERAL", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="矿物质/电解质类",
            source_type="mineral",
            animal_source=None,
            primary_nutrition_role="矿物质补充",
            nutrition_category="mineral",
            domain_attributes={"mineral_type": mineral_type, "micronutrient_source_type": "fortified" if mineral_type != "natural" else "mineral"},
            function_attributes={"micronutrient_support": "medium"},
            confidence=0.76,
            reason="粗匹配矿物质大类(矿物质/电解质类)",
        )

    # 7. Amino acids (氨基酸类)
    if re.search(r"牛磺酸|蛋氨酸|赖氨酸|色氨酸|精氨酸|苏氨酸|缬氨酸|亮氨酸|异亮氨酸|左旋肉碱|肉碱|半胱氨酸|甘氨酸|谷氨酰胺", cleaned):
        vid = _virtual_id("AMINO", "AMINO", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="氨基酸类",
            source_type="synthetic",
            animal_source=None,
            primary_nutrition_role="氨基酸补充",
            nutrition_category="other",
            domain_attributes={},
            function_attributes={},
            confidence=0.8,
            reason="粗匹配氨基酸大类(氨基酸类)",
        )

    # 8. Vitamins (维生素类)
    if re.search(r"维生素|维他命|叶酸|生物素|烟酸|烟酰胺|泛酸|氯化胆碱|胆碱|生育酚|胡萝卜素|视黄醇|核黄素|硫胺素|吡哆醇|钴胺素|抗坏血酸|肌醇", cleaned, re.I):
        is_antiox = bool(re.search(r"维生素[CE]|生育酚|抗坏血酸|胡萝卜素", cleaned, re.I))
        vid = _virtual_id("VIT", "VITAMIN", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="维生素类",
            source_type="synthetic",
            animal_source=None,
            primary_nutrition_role="抗氧化支持" if is_antiox else "维生素补充",
            nutrition_category="antioxidant" if is_antiox else "vitamin",
            domain_attributes={"antioxidant_type": "natural_vitamin"} if is_antiox else {},
            function_attributes={"antioxidant_support": "medium"} if is_antiox else {},
            confidence=0.78,
            reason="粗匹配维生素大类(维生素类)",
        )

    # 9. Yeast & Fermentation (酵母/发酵产物类)
    if re.search(r"酵母|啤酒酵母|酵母水解物|酵母提取物|酵母细胞壁|发酵产物|发酵物", cleaned):
        vid = _virtual_id("YEAST", "YEAST", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="酵母/发酵产物类",
            source_type="microbial",
            animal_source=None,
            primary_nutrition_role="适口性支持",
            nutrition_category="other",
            domain_attributes={},
            function_attributes={},
            confidence=0.76,
            reason="粗匹配酵母发酵大类(酵母/发酵产物类)",
        )

    # 10. Dairy & Palatants (乳制品/适口性类)
    if re.search(r"羊奶|羊乳|牛奶|牛乳|乳粉|奶粉|乳清|奶酪|干酪|芝士|乳铁蛋白|初乳|酸奶|调味料|风味剂|诱食剂|水解蛋白粉|肉味", cleaned):
        vid = _virtual_id("DAIRY", "PALATANT", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="乳制品/适口性类",
            source_type="animal",
            animal_source=None,
            primary_nutrition_role="适口性支持",
            nutrition_category="other",
            domain_attributes={},
            function_attributes={},
            confidence=0.72,
            reason="粗匹配乳制品/适口性大类(乳制品/适口性类)",
        )

    # 11. Animal Proteins (鸡/鸭/火鸡/鱼/甲壳/牛/羊/兔/蛋/其他动物蛋白)
    if re.search(
        r"肉|鸡|鸭|火鸡|鹅|鸽|鹌鹑|牛|羊|猪|兔|鹿|袋鼠|鸵鸟|鱼|三文鱼|鲑|鳕|鱈|鲱|沙丁|金枪|鲭|鳀|秋刀|多春|马鲛|鲽|比目|磷虾|虾|贻贝|青口|贝|蟹|螺|蛋|肝|心|肺|肾|脾|胗|胃|骨|血浆|胶原|禽|内脏",
        cleaned,
    ) and not re.search(r"丝兰|车前|苹果|蓝莓|蔓越莓|南瓜|胡萝卜|红薯|木薯|马铃薯|土豆|豌豆|扁豆|绿豆|鹰嘴豆|玉米|大米|糙米|小麦|燕麦", cleaned):
        family, animal_source, fam_code = _infer_animal_family(cleaned)
        form = _infer_protein_form(cleaned)
        is_organ = bool(re.search(r"肝|心|肺|肾|脾|胗|胃|内脏", cleaned))
        is_egg = family == "蛋类"
        vid = _virtual_id("PROT", fam_code, norm)
        domain_attrs: dict[str, Any] = {"protein_form": form}
        func_attrs: dict[str, Any] = {}
        if is_organ:
            domain_attrs["micronutrient_source_type"] = "animal_organ"
            func_attrs["micronutrient_support"] = "medium"
        elif is_egg:
            domain_attrs["micronutrient_source_type"] = "egg"
            func_attrs["micronutrient_support"] = "medium"
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family=family,
            source_type="animal",
            animal_source=animal_source,
            primary_nutrition_role="蛋白质供给",
            nutrition_category="protein",
            domain_attributes=domain_attrs,
            function_attributes=func_attrs,
            is_protein=True,
            is_plant_protein=False,
            protein_form=form,
            confidence=0.74,
            reason=f"粗匹配动物蛋白大类({family}/{animal_source})",
        )

    # 12. Carbohydrates / Starches (根茎/淀粉类, 谷物/淀粉类, 豆类/淀粉类, 糖/适口性碳水类)
    if re.search(r"红薯|紫薯|甘薯|地瓜|木薯|马铃薯|土豆|山药|芋头|葛根|薯干|薯粉|薯淀粉", cleaned):
        vid = _virtual_id("CARB", "TUBER", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="根茎/淀粉类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="碳水供给",
            nutrition_category="carbohydrate",
            domain_attributes={"starch_category": "tuber"},
            function_attributes={},
            confidence=0.74,
            reason="粗匹配根茎淀粉大类(根茎/淀粉类)",
        )
    if re.search(r"豌豆|鹰嘴豆|扁豆|红扁豆|绿扁豆|绿豆|黑豆|蚕豆|黄豆|大豆|芸豆|豆粕|豆渣|豆粉", cleaned):
        vid = _virtual_id("CARB", "LEGUME", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="豆类/淀粉类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="碳水供给",
            nutrition_category="carbohydrate",
            domain_attributes={"starch_category": "legume"},
            function_attributes={},
            confidence=0.72,
            reason="粗匹配豆类淀粉大类(豆类/淀粉类)",
        )
    if re.search(r"糙米|大米|碎米|白米|稻谷|小麦|全麦|玉米|燕麦|大麦|高粱|小米|藜麦|荞麦|黑麦|谷物|米饭|面粉", cleaned):
        vid = _virtual_id("CARB", "GRAIN", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="谷物/淀粉类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="碳水供给",
            nutrition_category="carbohydrate",
            domain_attributes={"starch_category": "grain"},
            function_attributes={},
            confidence=0.74,
            reason="粗匹配谷物淀粉大类(谷物/淀粉类)",
        )
    if re.search(r"淀粉|糊精|麦芽糊精|葡萄糖|蔗糖|果糖|糖蜜|麦芽糖", cleaned):
        vid = _virtual_id("CARB", "FLOUR", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="糖/适口性碳水类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="碳水供给",
            nutrition_category="carbohydrate",
            domain_attributes={"starch_category": "flour"},
            function_attributes={},
            confidence=0.70,
            reason="粗匹配淀粉碳水大类(糖/适口性碳水类)",
        )

    # 13. Fruits & Vegetables (果蔬类 - antioxidant vs fiber)
    if re.search(r"蓝莓|蔓越莓|树莓|黑莓|草莓|越橘|石榴|桑葚|枸杞|番茄|西红柿|蓝藻|螺旋藻|葡萄籽", cleaned):
        vid = _virtual_id("ANTIOX", "FRUIT", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="果蔬类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="抗氧化支持",
            nutrition_category="antioxidant",
            domain_attributes={"antioxidant_type": "phytochemical"},
            function_attributes={"antioxidant_support": "medium"},
            confidence=0.72,
            reason="粗匹配抗氧化果蔬大类(果蔬类)",
        )
    if re.search(r"南瓜|胡萝卜|苹果|梨|西蓝花|西兰花|菠菜|芹菜|卷心菜|甘蓝|紫甘蓝|羽衣甘蓝|冬瓜|黄瓜|白菜|青菜|生菜|豌豆苗|苜蓿|蔬菜|水果|果蔬|果粉|蔬粉|蔓越莓|香蕉|木瓜|菠萝|椰肉", cleaned):
        vid = _virtual_id("FIB", "FRUIT_VEG", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="果蔬类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="膳食纤维支持",
            nutrition_category="fiber",
            domain_attributes={"fiber_solubility": "mixed", "fermentability": "medium", "fiber_functions": ["bulk"]},
            function_attributes={},
            confidence=0.70,
            reason="粗匹配果蔬纤维大类(果蔬类)",
        )

    # 14. Botanicals & Plant Antioxidants (草本/植物功能原料类)
    if re.search(r"迷迭香|茶多酚|绿茶|姜黄|万寿菊|叶黄素|虾青素|番茄红素|花青素|白藜芦醇|抗氧化", cleaned):
        vid = _virtual_id("ANTIOX", "BOTANICAL", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="草本/植物功能原料类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="抗氧化支持",
            nutrition_category="antioxidant",
            domain_attributes={"antioxidant_type": "plant_extract"},
            function_attributes={"antioxidant_support": "medium"},
            confidence=0.72,
            reason="粗匹配植物抗氧化大类(草本/植物功能原料类)",
        )
    if re.search(r"丝兰|蒲公英|金银花|黄芪|党参|菊花|薄荷|洋甘菊|猫薄荷|车前草|决明子|甘草|山楂|陈皮|茯苓|薏米|海带|海藻|褐藻|紫菜|亚麻籽|草本|提取物|植物粉|叶粉|花粉|根粉|籽粉", cleaned):
        vid = _virtual_id("BOT", "BOTANICAL", norm)
        return _build_virtual_result(
            raw_name=raw,
            normalized_name=cleaned,
            virtual_id=vid,
            ingredient_family="草本/植物功能原料类",
            source_type="plant",
            animal_source=None,
            primary_nutrition_role="草本功能支持",
            nutrition_category="botanical",
            domain_attributes={},
            function_attributes={},
            confidence=0.68,
            reason="粗匹配草本植物大类(草本/植物功能原料类)",
        )

    # 15. Functional Additives / Catch-all (复合添加剂类) — guarantees 100% pass-through
    vid = _virtual_id("ADD", "COMPOUND", norm)
    return _build_virtual_result(
        raw_name=raw,
        normalized_name=cleaned,
        virtual_id=vid,
        ingredient_family="复合添加剂类",
        source_type="synthetic" if re.search(r"酸|盐|酯|醇|酮|剂|素|胺|钠|钾|钙|磷", cleaned) else "other",
        animal_source=None,
        primary_nutrition_role="复合功能",
        nutrition_category="other",
        domain_attributes={},
        function_attributes={},
        confidence=0.50,
        reason="兜底粗匹配复合功能大类(复合添加剂类)",
    )


def _build_virtual_result(
    *,
    raw_name: str,
    normalized_name: str,
    virtual_id: str,
    ingredient_family: str,
    source_type: str,
    animal_source: str | None,
    primary_nutrition_role: str,
    nutrition_category: str,
    domain_attributes: dict[str, Any],
    function_attributes: dict[str, Any],
    confidence: float,
    reason: str,
    is_protein: bool = False,
    is_plant_protein: bool = False,
    protein_form: str | None = None,
) -> dict[str, Any]:
    science_profile = {
        "standard_ingredient_id": virtual_id,
        "science_status": "active",
        "profile_version": VIRTUAL_MAPPING_VERSION,
        "nutrition_category": nutrition_category,
        "domain_attributes_json": domain_attributes,
        "function_attributes_json": function_attributes,
    }
    return {
        "raw_name": raw_name,
        "normalized_name": normalized_name,
        "standard_ingredient_id": virtual_id,
        "standard_name": normalized_name or raw_name,
        "ingredient_family": ingredient_family,
        "source_type": source_type,
        "animal_source": animal_source,
        "primary_nutrition_role": primary_nutrition_role,
        "protein_form": protein_form,
        "match_method": "virtual_coarse_match",
        "confidence": confidence,
        "is_virtual": True,
        "is_ignored": False,
        "is_protein": is_protein,
        "is_plant_protein": is_plant_protein,
        "coarse_match_reason": reason,
        "science_profile": science_profile,
        "features_json": {
            "virtual_ingredient": {
                "is_virtual": True,
                "virtual_standard_ingredient_id": virtual_id,
                "mapped_family": ingredient_family,
                "version": VIRTUAL_MAPPING_VERSION,
                "reason": reason,
                "confidence": confidence,
            },
            "coarse_proxy": {
                "is_proxy": True,
                "version": VIRTUAL_MAPPING_VERSION,
                "confidence": confidence,
                "category": nutrition_category,
                "ingredient_family": ingredient_family,
                "source_type": source_type,
                "primary_nutrition_role": primary_nutrition_role,
                "science_profile": science_profile,
            },
        },
    }


def _load_formal_ingredient_reference(conn) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str]]:
    """Read-only lookup tables from formal master tables."""
    lookup: dict[str, dict[str, Any]] = {}
    science_profiles: dict[str, dict[str, Any]] = {}
    noise_names: set[str] = set()

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT standard_ingredient_id, standard_name, ingredient_family,
                   source_type, animal_source, primary_nutrition_role
            FROM catfood_standard_ingredient
            WHERE active = 1
            """
        )
        by_id: dict[str, dict[str, Any]] = {}
        for row in cur.fetchall() or []:
            sid = str(row["standard_ingredient_id"])
            by_id[sid] = row
            for key in (_clean_text(row.get("standard_name")).lower(), _compact_key(row.get("standard_name"))):
                if key:
                    lookup.setdefault(key, {**row, "_match_method": "exact_standard", "_confidence": 1.0})

        cur.execute(
            """
            SELECT standard_ingredient_id, alias_names
            FROM catfood_standard_ingredient_alias
            """
        )
        for row in cur.fetchall() or []:
            sid = str(row.get("standard_ingredient_id") or "")
            target = by_id.get(sid)
            if not target:
                continue
            raw_aliases = row.get("alias_names")
            if isinstance(raw_aliases, str):
                text_aliases = raw_aliases.strip()
                if text_aliases.startswith("["):
                    try:
                        parsed = json.loads(text_aliases)
                        alias_list = [str(v) for v in parsed] if isinstance(parsed, list) else []
                    except ValueError:
                        alias_list = re.split(r"[,，、;；|｜/\n]+", text_aliases)
                else:
                    alias_list = re.split(r"[,，、;；|｜/\n]+", text_aliases)
            elif isinstance(raw_aliases, list):
                alias_list = [str(v) for v in raw_aliases]
            else:
                alias_list = []
            for alias in alias_list:
                for key in (_clean_text(alias).lower(), _compact_key(alias)):
                    if key:
                        lookup.setdefault(key, {**target, "_match_method": "alias_standard", "_confidence": 0.96})

        cur.execute(
            """
            SELECT standard_ingredient_id, nutrition_category, domain_attributes_json,
                   function_attributes_json, science_status, profile_version
            FROM catfood_ingredient_science_profile
            WHERE science_status = 'active'
            """
        )
        for row in cur.fetchall() or []:
            sid = str(row["standard_ingredient_id"])
            science_profiles[sid] = dict(row)

        try:
            cur.execute("SELECT raw_name, normalized_raw_name FROM catfood_ingredient_noise_pool WHERE active = 1")
            for row in cur.fetchall() or []:
                for col in ("normalized_raw_name", "raw_name"):
                    key = _compact_key(row.get(col))
                    if key:
                        noise_names.add(key)
        except pymysql.MySQLError:
            pass

    return lookup, science_profiles, noise_names


def map_ingredients_for_temp_formula(
    ingredient_text: Any,
    *,
    conn=None,
    reference_bundle: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], set[str]] | None = None,
) -> dict[str, Any]:
    """Map every ingredient in ``ingredient_text`` to either a real formal
    standard ingredient or a deterministic virtual standard ingredient linked
    to a real major category.

    Never writes to any formal table and never raises due to unmatched items.
    """
    main_text = _strip_additive_section(ingredient_text)
    raw_items = _split_raw_ingredients(main_text)

    if reference_bundle is not None:
        lookup, formal_profiles, noise_names = reference_bundle
    else:
        owns_conn = conn is None
        conn = conn or pymysql.connect(
            **get_mysql_config(),
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=True,
        )
        try:
            lookup, formal_profiles, noise_names = _load_formal_ingredient_reference(conn)
        finally:
            if owns_conn:
                conn.close()

    mapped_items: list[dict[str, Any]] = []
    combined_science_profiles: dict[str, dict[str, Any]] = {}
    matched_standard_count = 0
    virtual_ingredient_count = 0
    ignored_ingredient_count = 0

    for position, raw_name in enumerate(raw_items, start=1):
        cleaned = _strip_annotations(raw_name)
        compact = _compact_key(cleaned) or _compact_key(raw_name)
        if not compact or compact in noise_names or _STRUCTURAL_COMPOUND_RE.match(raw_name):
            ignored_ingredient_count += 1
            mapped_items.append(
                {
                    "position": position,
                    "raw_name": raw_name,
                    "normalized_name": cleaned or raw_name,
                    "standard_ingredient_id": None,
                    "standard_name": None,
                    "ingredient_family": None,
                    "source_type": None,
                    "animal_source": None,
                    "primary_nutrition_role": None,
                    "protein_form": None,
                    "match_method": "ignored_noise",
                    "confidence": 1.0,
                    "is_virtual": False,
                    "is_ignored": True,
                    "is_protein": False,
                    "is_plant_protein": False,
                    "science_profile": None,
                    "features_json": {},
                }
            )
            continue

        matched = (
            lookup.get(cleaned.lower())
            or lookup.get(compact)
            or lookup.get(_clean_text(raw_name).lower())
        )
        if matched:
            sid = str(matched["standard_ingredient_id"])
            prof = formal_profiles.get(sid)
            if not prof:
                # Formal ingredient exists but lacks an active science profile:
                # synthesize a fallback science profile so calculation never blocks!
                fallback = coarse_match_virtual_ingredient(matched.get("standard_name") or cleaned)
                prof = {
                    **fallback["science_profile"],
                    "standard_ingredient_id": sid,
                }
            combined_science_profiles[sid] = prof
            domain_attrs = prof.get("domain_attributes_json")
            if isinstance(domain_attrs, str):
                try:
                    domain_attrs = json.loads(domain_attrs)
                except ValueError:
                    domain_attrs = {}
            domain_attrs = domain_attrs if isinstance(domain_attrs, dict) else {}
            is_prot = (
                str(prof.get("nutrition_category") or "") == "protein"
                or str(matched.get("primary_nutrition_role") or "") == "蛋白质供给"
            )
            is_plant_prot = is_prot and str(matched.get("source_type") or "") == "plant"
            protein_form = domain_attrs.get("protein_form") or (
                _infer_protein_form(cleaned) if is_prot else None
            )
            matched_standard_count += 1
            mapped_items.append(
                {
                    "position": position,
                    "raw_name": raw_name,
                    "normalized_name": cleaned or raw_name,
                    "standard_ingredient_id": sid,
                    "standard_name": matched.get("standard_name"),
                    "ingredient_family": matched.get("ingredient_family"),
                    "source_type": matched.get("source_type"),
                    "animal_source": matched.get("animal_source"),
                    "primary_nutrition_role": matched.get("primary_nutrition_role"),
                    "protein_form": protein_form,
                    "match_method": matched.get("_match_method") or "exact_standard",
                    "confidence": float(matched.get("_confidence") or 1.0),
                    "is_virtual": False,
                    "is_ignored": False,
                    "is_protein": is_prot,
                    "is_plant_protein": is_plant_prot,
                    "science_profile": prof,
                    "features_json": {},
                }
            )
            continue

        virtual = coarse_match_virtual_ingredient(raw_name)
        virtual["position"] = position
        vid = str(virtual["standard_ingredient_id"])
        combined_science_profiles[vid] = virtual["science_profile"]
        virtual_ingredient_count += 1
        mapped_items.append(virtual)

    effective_items = [item for item in mapped_items if not item.get("is_ignored")]
    return {
        "main_ingredient_text": main_text,
        "items": mapped_items,
        "effective_items": effective_items,
        "science_profiles": combined_science_profiles,
        "total_ingredient_count": len(mapped_items),
        "matched_standard_count": matched_standard_count,
        "virtual_ingredient_count": virtual_ingredient_count,
        "ignored_ingredient_count": ignored_ingredient_count,
        "virtual_ingredients": [
            {
                "position": item["position"],
                "raw_name": item["raw_name"],
                "virtual_standard_ingredient_id": item["standard_ingredient_id"],
                "mapped_family": item["ingredient_family"],
                "primary_nutrition_role": item["primary_nutrition_role"],
                "source_type": item["source_type"],
                "animal_source": item.get("animal_source"),
                "confidence": item["confidence"],
                "reason": item.get("coarse_match_reason") or "",
            }
            for item in mapped_items
            if item.get("is_virtual")
        ],
    }
