"""Summarize extracted fields by their actual values and distinct comments."""
from collections import defaultdict

FIELDS = {'object': '对象', 'phenomenon': '现象', 'scenario': '场景',
          'observation': '观察', 'cause': '原因', 'action': '措施',
          'outcome': '结果', 'question_text': '问题'}
OBJECT_LABELS = {'species': '物种', 'breed': '品种', 'age': '年龄', 'life_stage': '生命阶段'}


def summarize(comments, include_ids=False):
    grouped = {name: {} for name in FIELDS}
    covered = {name: set() for name in FIELDS}
    for comment in comments:
        cid = str(comment['id'])
        for record in comment['records']:
            for name in FIELDS:
                value = record.get(name)
                if name == 'object':
                    items = [{'text': OBJECT_LABELS.get(k, k) + '：' + str(v)}
                             for k, v in (value or {}).items() if v] if isinstance(value, dict) else []
                else:
                    items = value if isinstance(value, list) else []
                for item in items:
                    if isinstance(item, str):
                        text, nature, status, quote = item.strip(), '', '', ''
                    elif isinstance(item, dict):
                        text = str(item.get('text') or item.get('name') or item.get('result') or '').strip()
                        if name == 'action' and text:
                            attributes = []
                            for key,label in [('frequency','频率'),('product','产品'),('method','方式'),('dosage','剂量'),('duration','时长'),('purpose','目的')]:
                                v=item.get(key)
                                if v:
                                    attributes.append(label+'：'+('、'.join(map(str,v)) if isinstance(v,list) else str(v)))
                            if attributes:text += '（'+'；'.join(attributes)+'）'
                        nature = str(item.get('nature') or '')
                        status = str((item.get('direction') if name=='outcome' else item.get('status')) or '')
                        quote = str(item.get('quote') or '')
                    else:
                        continue
                    if not text:
                        continue
                    key = (text, nature, status)
                    entry = grouped[name].setdefault(key, {'text': text, 'nature': nature,
                        'status': status, 'comment_ids': set(), 'examples': []})
                    entry['comment_ids'].add(cid); covered[name].add(cid)
                    if quote and quote not in entry['examples'] and len(entry['examples']) < 3:
                        entry['examples'].append(quote)
    fields = []
    for name, label in FIELDS.items():
        values = []
        for entry in grouped[name].values():
            ids = entry.pop('comment_ids')
            values.append({**entry, 'comment_count': len(ids), **({'comment_ids': sorted(ids)} if include_ids else {})})
        values.sort(key=lambda x: (-x['comment_count'], x['text'], x['nature'], x['status']))
        fields.append({'name': name, 'label': label, 'comment_count': len(covered[name]),
                       'distinct_values': len(values), 'values': values})
    return {'total_comments': len(comments), 'fields': fields,
            'method': '按字段原值、性质和措施状态统计不同评论数；未做语义归并。'}
