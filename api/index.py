import os
import re
import json
import traceback
from collections import Counter
from flask import Flask, request, jsonify, Response
from google.oauth2 import service_account
from googleapiclient.discovery import build
import anthropic

app = Flask(__name__)

SPREADSHEET_ID = os.environ.get('SPREADSHEET_ID', '1Y-BpCKJxuvWlAD22KORs5IMfrjk51Fcq63CEHoRGMtQ')
SHEET_NAME = os.environ.get('SHEET_NAME', 'Sheet1')


def get_sheets_service():
    file_path = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE')
    if file_path:
        with open(file_path, encoding='utf-8') as f:
            creds_dict = json.load(f)
    else:
        creds_dict = json.loads(os.environ.get('GOOGLE_SERVICE_ACCOUNT_JSON').strip())
    creds = service_account.Credentials.from_service_account_info(
        creds_dict,
        scopes=['https://www.googleapis.com/auth/spreadsheets.readonly']
    )
    return build('sheets', 'v4', credentials=creds, cache_discovery=False)


def get_as_records(product_code, color):
    service = get_sheets_service()
    result = service.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=f"'{SHEET_NAME}'!A2:AQ"
    ).execute()

    rows = result.get('values', [])
    records = []

    for row in rows:
        # 최소 7컬럼(조치요구내역까지) 있어야 유효한 데이터
        if len(row) < 7:
            continue

        row_product = row[2] if len(row) > 2 else ''
        row_color = row[3] if len(row) > 3 else ''

        # 제품코드 필터 (필수), 색상 필터 (입력된 경우만)
        if row_product.strip().upper() != product_code.strip().upper():
            continue
        if color and row_color.strip().upper() != color.strip().upper():
            continue

        parts = []
        for i in range(10):
            base = 7 + i * 4
            code = row[base] if base < len(row) else ''
            color_code = row[base + 1] if base + 1 < len(row) else ''
            qty = row[base + 2] if base + 2 < len(row) else ''
            name = row[base + 3] if base + 3 < len(row) else ''
            if code:
                parts.append({'품목코드': code, '색상': color_code, '조치수량': qty, '품목명': name})

        records.append({
            '접수일자': row[4] if len(row) > 4 else '',
            '출고예정일': row[5] if len(row) > 5 else '',
            '제품코드': row_product,
            '색상코드': row_color,
            '조치요구내역': row[6] if len(row) > 6 else '',
            '부품': parts
        })

    return records[-500:]


def aggregate_parts(records):
    """부품 빈출 집계 - Claude 없이 Python으로 처리"""
    counter = Counter()
    part_info = {}
    qty_counter = {}  # 품목코드별 조치수량 빈도
    for record in records:
        for part in record['부품']:
            code = part['품목코드']
            if code:
                counter[code] += 1
                if code not in part_info:
                    part_info[code] = {'색상': part['색상'], '품목명': part['품목명']}
                qty = part['조치수량']
                if qty:
                    qty_counter.setdefault(code, Counter())[qty] += 1

    result = []
    for code, count in counter.most_common(10):
        info = part_info[code]
        qty = qty_counter.get(code, Counter()).most_common(1)
        result.append({
            '품목코드': code,
            '색상': info['색상'],
            '조치수량': qty[0][0] if qty else '1',
            '품목명': info['품목명'],
            '이유': f'과거 이력 {count}건에서 출고'
        })
    return result


@app.route('/')
def index():
    html_path = os.path.join(os.path.dirname(__file__), '..', 'templates', 'index.html')
    with open(html_path, encoding='utf-8') as f:
        return Response(f.read(), mimetype='text/html')


@app.route('/api/recommend', methods=['POST'])
def recommend():
    data = request.get_json()
    product_code = (data.get('product_code') or '').strip()
    color = (data.get('color') or '').strip()
    symptoms = (data.get('symptoms') or '').strip()

    if not product_code or not symptoms:
        return jsonify({'error': '제품코드와 증상을 입력해주세요.'}), 400

    try:
        records = get_as_records(product_code, color)
    except Exception as e:
        print(traceback.format_exc())
        return jsonify({'error': f'구글 시트 연결 오류: {str(e)}'}), 500

    if not records:
        msg = f'제품코드 {product_code}'
        if color:
            msg += f' / 색상 {color}'
        msg += '에 해당하는 AS 이력이 없습니다.'
        return jsonify({'error': msg}), 404

    # Claude: 증상 유사도 판단 - Python 키워드 필터로 50건으로 압축 후 전달
    keywords = [w for w in symptoms.replace(',', ' ').split() if len(w) >= 2]

    def keyword_score(text):
        return sum(1 for kw in keywords if kw in text)

    candidates = [
        {'i': i, 's': r['조치요구내역'], '_score': keyword_score(r['조치요구내역'])}
        for i, r in enumerate(records)
        if r['조치요구내역']
    ]
    # 키워드 매칭 건 우선, 없으면 최근 50건
    matched = [c for c in candidates if c['_score'] > 0]
    if len(matched) < 50:
        unmatched = [c for c in candidates if c['_score'] == 0]
        matched = matched + unmatched[:50 - len(matched)]
    matched = matched[:50]
    symptom_list = [{'i': c['i'], 's': c['s']} for c in matched]
    symptom_text = json.dumps(symptom_list, ensure_ascii=False)

    prompt = f"""접수증상: {symptoms}

아래 목록에서 접수증상과 유사한 건의 i값과 유사도만 JSON으로 반환하시오.
{symptom_text}

{{"similar_cases":[{{"i":0,"유사도":"높음"}}],"분석":"한줄요약"}}"""

    try:
        client = anthropic.Anthropic(api_key=os.environ.get('ANTHROPIC_API_KEY'))
        message = client.messages.create(
            model='claude-sonnet-4-6',
            max_tokens=1024,
            messages=[{'role': 'user', 'content': prompt}]
        )
        response_text = message.content[0].text
        print(f"[토큰] 입력: {message.usage.input_tokens}, 출력: {message.usage.output_tokens}", flush=True)

        start = response_text.find('{')
        end = response_text.rfind('}') + 1
        claude_result = json.loads(response_text[start:end])

        # 인덱스로 원본 데이터 조회
        record_map = {i: r for i, r in enumerate(records)}
        similar_cases = []
        similar_records = []
        for c in claude_result.get('similar_cases', []):
            idx = c.get('i')
            r = record_map.get(idx)
            if r:
                similar_cases.append({
                    '유사도': c.get('유사도', ''),
                    '증상': r['조치요구내역'],
                    '조치날짜': r['접수일자']
                })
                similar_records.append(r)

        # 유사 케이스에서만 부품 집계
        recommended_parts = aggregate_parts(similar_records) if similar_records else []

        return jsonify({
            'recommended_parts': recommended_parts,
            'similar_cases': similar_cases,
            '분석': claude_result.get('분석', '')
        })

    except Exception as e:
        return jsonify({'error': f'AI 분석 오류: {str(e)}'}), 500
