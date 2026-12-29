"""Task-centred view of the pipeline review queue."""
from services import orchestrator_service as jobs
from services.pipeline_recalculation_service import HUMAN_REVIEW_WAIT_REASONS, MAPPING_MISMATCH_PREFIX

VIEWS = {'attention', 'processing', 'completed', 'cancelled'}


def classify_task(row):
    """Assign exactly one category, with human blockers taking precedence."""
    if row['task_status'] == 'cancelled':
        return 'cancelled'
    if row.get('mapping_mismatch') or row.get('blocker_code') or row['task_status'] in {'failed', 'need_review', 'waiting_input'}:
        return 'attention'
    waiting_reason = str(row.get('waiting_reason') or '').strip()
    if row.get('queue_task_id') and (waiting_reason in HUMAN_REVIEW_WAIT_REASONS
                                     or waiting_reason.startswith(MAPPING_MISMATCH_PREFIX)):
        return 'attention'
    if row.get('queue_task_id') or row['task_status'] in {'created', 'processing'}:
        return 'processing'
    if (row.get('result_stage') == 'provisional' or row.get('overall_status') == 'provisional_ready'
            or (row.get('input_stage') == 'provisional' and row.get('result_stage') != 'official')):
        return 'attention'
    if row['task_status'] in {'done', 'success'}:
        return 'completed'
    return 'attention'


def list_tasks(view='attention', page=1, page_size=30):
    if view not in VIEWS:
        raise ValueError('无效的任务筛选')
    jobs.init_db()
    page = max(1, int(page))
    page_size = max(1, min(int(page_size), 100))
    matching = []
    offset = 0
    # Categorize before pagination so tasks cannot disappear between filters.
    with jobs._connect() as conn:
        with conn.cursor() as cur:
            while len(matching) < page * page_size + 1:
                cur.execute('''SELECT t.*, n.node_code blocker_code, n.node_name blocker_name,
                    n.node_status blocker_status, n.error_message blocker_error,
                    rq.task_id queue_task_id, rq.waiting_reason,
                    fs.output_json standard_output, fi.output_json input_output,
                    ocr.output_json ocr_output, p.overall_status, p.unmatched_ingredient_count,
                    CASE WHEN calc_run.status='published' THEN calc_run.result_stage ELSE NULL END result_stage,
                    inp.result_stage input_stage, inp.quality_flags_json,
                    m.formula_id mapped_formula_id
                    FROM pipeline_task t
                    LEFT JOIN pipeline_task_node n ON n.id=(SELECT n2.id FROM pipeline_task_node n2
                      WHERE n2.task_id=t.id AND n2.node_status IN ('failed','need_review','blocked')
                      ORDER BY CASE n2.node_status WHEN 'failed' THEN 0 WHEN 'need_review' THEN 1 ELSE 2 END,
                               n2.priority,n2.id LIMIT 1)
                    LEFT JOIN pipeline_recalculation_request rq ON rq.task_id=t.id
                    LEFT JOIN formula_calculation_task calc_task ON calc_task.task_id COLLATE utf8mb4_unicode_ci=t.id
                    LEFT JOIN formula_calculation_run calc_run ON calc_run.id=calc_task.run_id
                    LEFT JOIN pipeline_node_output fs ON fs.task_id=t.id AND fs.node_code='formula_standardize'
                    LEFT JOIN pipeline_node_output fi ON fi.task_id=t.id AND fi.node_code='formula_input_build'
                    LEFT JOIN pipeline_node_output ocr ON ocr.task_id=t.id AND ocr.node_code='ocr_formula'
                    LEFT JOIN catfood_ocr_standard_mapping m ON m.source_id=CAST(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(ocr.output_json,'$.source_id')),'null') AS UNSIGNED)
                    LEFT JOIN catfood_formula_feature_profile p ON p.formula_id=CAST(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(fi.output_json,'$.formula_id')),'null') AS UNSIGNED)
                    LEFT JOIN catfood_formula_feature_input inp ON inp.formula_id=p.formula_id
                    ORDER BY t.updated_at DESC,t.id DESC LIMIT %s OFFSET %s''', (200, offset))
                rows = cur.fetchall()
                for row in rows:
                    standard = jobs._json_loads(row.get('standard_output'), {})
                    input_data = jobs._json_loads(row.get('input_output'), {})
                    standardized_id = jobs._coerce_int(standard.get('formula_id'))
                    mapped_id = jobs._coerce_int(row.get('mapped_formula_id'))
                    row['mapping_mismatch'] = bool(standardized_id and mapped_id and standardized_id != mapped_id)
                    if classify_task(row) != view:
                        continue
                    matching.append({
                        'task_id': row['id'], 'task_type': row['task_type'], 'task_status': row['task_status'],
                        'payload': jobs._json_loads(row['payload_json'], {}), 'updated_at': str(row['updated_at']),
                        'blocker_code': row.get('blocker_code'), 'blocker_name': row.get('blocker_name'),
                        'blocker_status': row.get('blocker_status'), 'blocker_error': row.get('blocker_error'),
                        'task_error': row.get('error_message'), 'waiting_reason': row.get('waiting_reason'),
                        'queued': bool(row.get('queue_task_id')), 'result_stage': row.get('result_stage'), 'input_stage': row.get('input_stage'),
                        'overall_status': row.get('overall_status'), 'unmatched_count': row.get('unmatched_ingredient_count'),
                        'formula_id': jobs._coerce_int(input_data.get('formula_id')) or standardized_id,
                        'standard_formula_id': standardized_id, 'mapped_formula_id': mapped_id,
                        'mapping_mismatch': row['mapping_mismatch'],
                    })
                offset += len(rows)
                if len(rows) < 200:
                    break
    start = (page - 1) * page_size
    return {'ok': True, 'items': matching[start:start + page_size], 'page': page,
            'has_next': len(matching) > start + page_size}
