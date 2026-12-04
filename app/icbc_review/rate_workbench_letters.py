"""Validated workbench letter values and source-bound field anchors."""
from datetime import date
from decimal import Decimal
import json
import math
import re
import uuid

from .rate_workbench_import import WorkbenchError


def invalid(message, field=None):
    raise WorkbenchError(422, "INVALID_FIELD", message, [{"field": field, "row": None, "reason": message}])


def text(value, field, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        invalid("字段须为有界非空文字", field)
    return value.strip()


def identifier(value, field):
    return text(value, field, 160)


def iso_day(value, field):
    if not isinstance(value, str) or not re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        invalid("日期须为 YYYY-MM-DD", field)
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        invalid("无效自然日", field)


def currency(value):
    if not isinstance(value, str) or len(value) > 150 or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        invalid("年利率须为非负十进制百分数文本", "annualRatePct")
    number = format(Decimal(value), "f")
    return number.rstrip("0").rstrip(".") if "." in number else number


def sequence(value, field, *, limit=500):
    if not isinstance(value, list) or len(value) > limit:
        invalid("数组格式或长度无效", field)
    return value


def account(value, assigned=None, *, keep_missing_code=False):
    if not isinstance(value, dict):
        invalid("产品户格式无效", "accounts")
    aid = identifier(assigned if assigned is not None else value.get("accountId"), "accountId")
    if "accountId" in value and value["accountId"] != aid:
        invalid("账户标识与目标不一致", "accountId")
    result = {"accountId": aid}
    for field in ("productName", "productCode", "bankAccount"):
        if field == "productCode" and keep_missing_code and value.get(field) == "":
            result[field] = ""
        else:
            result[field] = text(value.get(field), field)
    payment = value.get("paymentAccount")
    if payment is not None and not isinstance(payment, str):
        invalid("大额支付账号须按文本传递", "paymentAccount")
    result["paymentAccount"] = text(payment, "paymentAccount") if payment and payment.strip() else None
    return result


def segment(value, fallback_end=None):
    if not isinstance(value, dict):
        invalid("利率段格式无效", "segments")
    sid = identifier(value.get("segmentId"), "segmentId")
    start = iso_day(value.get("effectiveDate"), "effectiveDate")
    end = value.get("endDateExclusive", fallback_end)
    if end is not None:
        end = iso_day(end, "endDateExclusive")
        if end <= start:
            invalid("结束日须晚于生效日", "endDateExclusive")
    return {"segmentId": sid, "effectiveDate": start, "annualRatePct": currency(value.get("annualRatePct")),
            "endDateExclusive": end}


def field_keys(accounts, segments):
    keys = {"bank"}
    for item in accounts:
        keys.update(item["accountId"]+"."+key for key in ("productName","productCode","bankAccount","paymentAccount"))
    for item in segments:
        keys.update(item["segmentId"]+"."+key for key in ("effectiveDate","annualRatePct","endDateExclusive"))
    return keys


def anchors(values, allowed, pages=()):
    result = {}
    for anchor in sequence(values, "anchors", limit=5000):
        if not isinstance(anchor, dict):
            invalid("锚点无效", "anchors")
        key = identifier(anchor.get("fieldKey"), "fieldKey")
        page, origin = anchor.get("page"), anchor.get("origin")
        box, span = anchor.get("box"), anchor.get("textRange")
        if key not in allowed or type(page) is not int or not 1 <= page <= 4096 or origin not in ("AUTO","MANUAL"):
            invalid("锚点字段、页码或来源无效", key)
        if pages and page not in pages:
            invalid("原件不存在此页", key)
        if box is None and span is None:
            invalid("锚点缺少位置", key)
        if box is not None:
            if not isinstance(box, dict) or set(box) != {"x","y","width","height"}:
                invalid("矩形无效", key)
            if not all(type(v) in (float,int) and math.isfinite(v) and 0 <= v <= 100 for v in box.values()):
                invalid("矩形数值无效", key)
            if box["width"] <= 0 or box["height"] <= 0 or box["x"] + box["width"] > 100.00000001 or box["y"] + box["height"] > 100.00000001:
                invalid("矩形超出原页", key)
        if span is not None:
            if (not isinstance(span,dict) or set(span) != {"start","end"}
                    or any(type(n) is not int for n in span.values()) or not 0 <= span["start"] < span["end"] <= 10_000_000):
                invalid("页内文字区间无效", key)
            page_text = pages.get(page) if pages else None
            if isinstance(page_text, str) and span["end"] > len(page_text.encode("utf-16-le")) // 2:
                invalid("文字区间超出原页", key)
        entry = dict(fieldKey=key,page=page,box=box,textRange=span,origin=origin)
        prior = result.get(key)
        if prior and prior["origin"] == origin and prior != entry:
            invalid("字段存在重复且冲突的锚点", key)
        if not prior or origin == "MANUAL":
            result[key] = entry
    return result


def uuid_id():
    return uuid.uuid4().hex


def json_text(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
