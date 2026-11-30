import csv
import io

import pytest
from openpyxl import Workbook

from services.douyin_pilot import parse_files


TERM = "猫咪软便"
AID = "7616318604032197366"
POST = {"aweme_id": AID, "title": "标题", "desc": "正文", "source_keyword": TERM}
COMMENT = {"aweme_id": AID, "标题": "标题", "内容": "正文", "帖子点赞量": "",
           "评论": "第一行,\n第二行", "评论时间": "", "检索词": TERM, "评论IP地址": ""}


def csv_data(*rows):
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=rows[0])
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def workbook(row):
    book = Workbook()
    sheet = book.active
    sheet.append(list(row))
    sheet.append(list(row.values()))
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_duplicate_and_placeholder_comments():
    posts, comments = parse_files(TERM, csv_data(POST), csv_data(COMMENT, COMMENT, dict(COMMENT, 评论="none")))
    assert len(posts) == len(comments) == 1
    assert comments[0]["aweme_id"] == AID
    assert comments[0]["comment_text"] == "第一行, 第二行"


def test_workbook_disguised_as_csv():
    _, comments = parse_files(TERM, csv_data(POST), workbook(COMMENT))
    assert comments[0]["aweme_id"] == AID
    with pytest.raises(ValueError, match="保存为文本"):
        parse_files(TERM, csv_data(POST), workbook(dict(COMMENT, aweme_id=int(AID))))


@pytest.mark.parametrize("change", [{"aweme_id": "12345678"}, {"检索词": "其他词"}])
def test_mixed_exports_are_rejected(change):
    with pytest.raises(ValueError):
        parse_files(TERM, csv_data(POST), csv_data(COMMENT | change))
