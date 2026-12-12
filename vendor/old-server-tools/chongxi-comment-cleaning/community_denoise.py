"""宠析阶段0：规则去噪。Python 3.10+，无第三方依赖。"""
import argparse
import csv
import json
import re
import unicodedata
from pathlib import Path
from collections import Counter

EMOJI = re.compile(r'\[(?:捂脸|尴尬|黑脸|尬笑|晕|抱紧自己|笑哭|哭|偷笑|赞|流泪|大笑|微笑|狗头|比心|色|鼓掌|呲牙|害羞|无语)\]')
# 只识别整条评论为 @ 昵称时的情况；不删除混合文本中的昵称。
MENTION_ONLY = re.compile(r'(?:@[\w.·-]+[~～]*\s*)+', re.UNICODE)
CHAT = {'哈哈','哈哈哈','哈哈哈哈','呵呵','嗯','嗯嗯','哦','哦哦','啊','啊啊','666','牛','点赞','路过','打卡','顶','谢谢','感谢','来了'}
CONTACT = {'vx','v信','微信','wx','私聊','加我','求vx','求微信'}
DEPENDENT = {'我家也是','我也是','一样','就是这样','同款','同问','是的','不是','对','不对','没有','有','用了','试过','好多了','没用','有效','正常','不正常'}
AD = re.compile(r'(?:加(?:我)?(?:微[信x]|vx|wx).{0,12}(?:购买|下单|代理|优惠|领取)|(?:招募|诚招)代理|私聊.{0,8}(?:购买|下单))', re.I)

def normalize(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value or '')).split())

def classify(raw):
    text = normalize(raw)
    if not text: return 'drop', 'empty', text
    # 仅用于判定，不覆盖原文。保留字母、汉字和数字。
    core = EMOJI.sub('', text).strip()
    compact = ''.join(c for c in core if c.isalnum()).lower()
    if not compact: return 'drop', 'emoji_or_punctuation', text
    if MENTION_ONLY.fullmatch(core):
        if re.search(r'[\u4e00-\u9fff]', core): return 'review', 'ambiguous_mention', text
        return 'drop', 'mention_only', text
    # 中文无空格的 @ 昵称可能混有正文，保守转人工复核。
    if core.startswith('@') and not re.search(r'\s', core) and len(core)>12:
        return 'review', 'ambiguous_mention', text
    if compact in CHAT or re.fullmatch(r'哈{2,}|呵{2,}|6{3,}', compact): return 'drop', 'social_only', text
    if compact in CONTACT: return 'drop', 'contact_only', text
    if AD.search(core): return 'review', 'suspected_ad', text
    if compact in DEPENDENT: return 'review', 'context_dependent', text
    if len(compact)<5: return 'review', 'short_text', text
    return 'keep', 'valid_candidate', text

def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as f:
        if path.suffix.lower()=='.csv':
            yield from csv.DictReader(f)
        else:
            for line in f:
                if line.strip(): yield json.loads(line)

def run(path, output):
    output.mkdir(parents=True, exist_ok=True)
    ids, author_text, texts = {}, {}, {}
    counts = Counter()
    from contextlib import ExitStack
    with ExitStack() as stack:
        handles = {s:stack.enter_context((output/f'{s}.jsonl').open('w',encoding='utf-8')) for s in ('keep','review','drop')}
        for n, row in enumerate(rows(path),1):
            raw = row.get('comment_text', row.get('comment',''))
            status, reason, clean = classify(raw)
            cid = str(row.get('comment_id') or row.get('id') or '')
            platform = str(row.get('platform') or 'input_dataset')
            post = str(row.get('post_id') or '')
            author = str(row.get('author_id') or '')
            id_key = (platform,cid) if cid else None
            author_key = (platform,post,author,clean) if post and author and clean else None
            duplicate_of = None
            if id_key and id_key in ids:
                old = ids[id_key]
                if old[1] == clean:
                    status, reason, duplicate_of = 'drop','duplicate_comment_id',old[0]
                else:
                    status, reason, duplicate_of = 'review','comment_id_conflict',old[0]
            elif author_key and author_key in author_text and status!='drop':
                # 同一作者同一帖子相同文本也可能是两次真实发布，不自动删除。
                status, reason, duplicate_of = 'review','same_author_post_text',author_text[author_key]
            elif clean and clean in texts and status!='drop':
                # 不同用户可能独立报告相同短语，只标记，不自动删除。
                duplicate_of = texts[clean]
            if id_key: ids.setdefault(id_key,(n,clean))
            if author_key: author_text.setdefault(author_key,n)
            if clean: texts.setdefault(clean,n)
            result = dict(row)
            result.update(comment_id=cid or f'{path.stem}:{n}', comment=str(raw or ''), clean_text=clean,
                          noise_status=status, noise_reason=reason, duplicate_of_row=duplicate_of,
                          source_row=n)
            handles[status].write(json.dumps(result,ensure_ascii=False)+'\n')
            counts[status]+=1; counts[reason]+=1
    print(json.dumps(dict(counts),ensure_ascii=False,indent=2))
    (output/'summary.json').write_text(json.dumps(dict(counts),ensure_ascii=False,indent=2),encoding='utf-8')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('input',type=Path,help='CSV 或 JSONL，包含 comment_text 或 comment')
    p.add_argument('--output',type=Path,default=Path('denoise_output'))
    a=p.parse_args(); run(a.input,a.output)
