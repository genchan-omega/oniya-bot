"""invest-jp.net の銘柄ページ（https://www.invest-jp.net/yuutai/detail/<コード>）の HTML を辞書に分解する。

cross-trading-management-app/scraper/create_db.py の parse_html と、その補助関数をそのまま写したもの。
取得（ダウンロード）は market.py が行う。
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup


def parse_number(text):
    """数値文字列をパース（カンマ、単位除去）"""
    if not text:
        return None
    text = (
        text.strip()
        .replace(",", "")
        .replace("株", "")
        .replace("円", "")
        .replace("%", "")
    )
    text = text.replace("百万", "")
    if not text or text == "---" or text == "-":
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_int(text):
    """整数としてパース"""
    val = parse_number(text)
    return int(val) if val is not None else None


# --- HTML操作ヘルパー ---
def cells(tr, name="td"):
    """trの直下のセルだけを返す（閉じタグ欠落でtrが入れ子になっても混ざらない）"""
    return tr.find_all(name, recursive=False)


def rows_of(table):
    """テーブルの全行（入れ子のtrも含めて平坦に）"""
    return table.find_all("tr")


def find_section_h3(soup, title):
    """優待本文(yuutai-body)の外にある、見出し完全一致のh3を返す"""
    for h3 in soup.find_all("h3"):
        if h3.find_parent(class_="yuutai-body"):
            continue
        if h3.get_text(strip=True) == title:
            return h3
    return None


def table_after(h3):
    """h3の直後の兄弟がtableならそれを返す（「なし」等のpならNone）"""
    nxt = h3.find_next_sibling() if h3 else None
    return nxt if nxt is not None and nxt.name == "table" else None


def text_with_breaks(el):
    return el.get_text("\n", strip=True)


SPLIT_RE = re.compile(r"([\d,]+)\s*株\s*⇒\s*([\d,]+)\s*株")
MIN_SHARES_RE = re.compile(r"([\d,]+)\s*株")


def parse_benefit_body(body, code):
    """優待本文を 見出し / 表の各行 / 前後の説明 に分解する"""
    sections, items = [], []
    cur = None

    def new_section(heading=""):
        nonlocal cur
        cur = {
            "code": code,
            "section_no": len(sections) + 1,
            "heading": heading,
            "pre_text": "",
            "post_text": "",
            "_has_table": False,
        }
        sections.append(cur)

    def append_text(key, text):
        cur[key] = (cur[key] + "\n" + text).strip() if cur[key] else text

    for el in body.find_all(recursive=False):
        if el.name == "h3":
            new_section(el.get_text(strip=True))
        elif el.name == "table":
            if cur is None or cur["_has_table"]:
                new_section()
            cur["_has_table"] = True
            row_no = 0
            for tr in rows_of(el):
                th = tr.find("th")
                td = tr.find("td")
                if not td:
                    continue
                row_no += 1
                cond = th.get_text(strip=True) if th else ""
                m = MIN_SHARES_RE.search(cond)
                items.append(
                    {
                        "code": code,
                        "section_no": cur["section_no"],
                        "row_no": row_no,
                        "condition": cond,
                        "min_shares": parse_int(m.group(1)) if m else None,
                        "content": td.get_text(" ", strip=True),
                    }
                )
        elif el.name == "p":
            if cur is None:
                new_section()
            append_text("post_text" if cur["_has_table"] else "pre_text", text_with_breaks(el))

    for s in sections:
        s.pop("_has_table")
    return sections, items


def parse_html(html_content):
    soup = BeautifulSoup(html_content, "html.parser")
    result = {}

    # 1. 基本情報の抽出
    code_elem = soup.find(attrs={"data-stock-code": True})
    if not code_elem:
        return None
    code = code_elem.text.strip()
    result["code"] = code

    # 銘柄名（h1は「銘柄名 (コード)」の形）
    h1 = soup.find("h1")
    full_title = h1.get_text(" ", strip=True) if h1 else ""
    result["name"] = full_title.split("(")[0].strip() if "(" in full_title else full_title

    # 信用区分: taishaku(貸借)、shinyou(信用)、hiseido(非制度)
    credit_elem = (
        soup.find(class_="taishaku")
        or soup.find(class_="shinyou")
        or soup.find(class_="hiseido")
    )
    result["credit_type"] = credit_elem.text.strip() if credit_elem else ""

    # 会社情報テーブルから抽出
    info_table = soup.find("table", attrs={"data-company-info": True})
    for k in (
        "industry", "shares_issued", "settlement_date", "benefit_rights_date",
        "established_date", "listed_date", "market", "company_url", "benefit_url",
    ):
        result[k] = ""
    result["lot_size"] = None

    if info_table:
        for row in info_table.find_all("tr"):
            th = row.find("th")
            td = row.find("td")
            if not th or not td:
                continue
            th_text = th.text.strip()
            td_text = td.text.strip()
            link = td.find("a")
            href = link["href"] if link and link.has_attr("href") else ""

            if "業種" in th_text:
                result["industry"] = td_text
            elif "発行済み株式数" in th_text:
                result["shares_issued"] = td_text
            elif "売買単位" in th_text:
                result["lot_size"] = parse_int(td_text)
            elif "決算日" in th_text:
                result["settlement_date"] = td_text
            elif "優待権利日" in th_text:
                result["benefit_rights_date"] = td_text
            elif "設立日" in th_text:
                result["established_date"] = td_text
            elif "上場日" in th_text:
                result["listed_date"] = td_text
            elif "上場市場" in th_text:
                result["market"] = td_text
            elif "会社HP" in th_text:
                result["company_url"] = href
            elif "優待ページ" in th_text:
                result["benefit_url"] = href

    # 優待内容
    benefit_body = soup.find(class_="yuutai-body")
    result["benefit_desc"] = (
        benefit_body.get_text("\n", strip=True) if benefit_body else ""
    )
    if benefit_body:
        result["benefit_sections"], result["benefit_items"] = parse_benefit_body(
            benefit_body, code
        )
    else:
        result["benefit_sections"], result["benefit_items"] = [], []

    # 2. 逆日歩データ（権利日ごと）
    fees = []
    fee_table = soup.find("table", attrs={"data-jsf-list": True})
    if fee_table:
        tbody = fee_table.find("tbody")
        for row in rows_of(tbody) if tbody else []:
            cols = cells(row)
            if len(cols) >= 10:
                # 日付は "2025-03-27" 形式のspan(PC表示用)から取得
                date_span = cols[0].find("span")
                date = (date_span or cols[0]).get_text(strip=True)
                fees.append(
                    {
                        "code": code,
                        "date": date,
                        "fee": parse_number(cols[1].text),
                        "max_fee": parse_number(cols[2].text),
                        "days": parse_int(cols[3].text),
                        "balance": parse_int(cols[4].text),
                        "balance_diff": parse_int(cols[5].text),
                        "volume": parse_int(cols[6].text),
                        "close_price": parse_number(cols[7].text),
                        "gap": parse_number(cols[8].text),
                        "dividend": parse_number(cols[9].text),
                        "restriction": cols[10].text.strip() if len(cols) > 10 else "",
                    }
                )
    result["fees"] = fees

    # 3. 配当金
    dividends = []
    h3 = find_section_h3(soup, "配当金")
    div_table = table_after(h3)
    if div_table:
        for row in rows_of(div_table):
            cols = cells(row)
            if len(cols) >= 2:
                period_text = cols[0].text.strip()
                dividends.append(
                    {
                        "code": code,
                        "period": period_text.replace(" 実", "").replace(" 予", ""),
                        "amount": parse_number(cols[1].text),
                        "is_forecast": 1 if "予" in period_text else 0,
                    }
                )
    result["dividends"] = dividends

    # 4. 適時開示情報
    disclosures = []
    disc_table = table_after(find_section_h3(soup, "適時開示情報"))
    if disc_table:
        for row in rows_of(disc_table):
            cols = cells(row)
            if len(cols) >= 2:
                link = cols[1].find("a")
                disclosures.append(
                    {
                        "code": code,
                        "date": cols[0].text.strip(),
                        "content": cols[1].text.strip(),
                        "url": link["href"] if link and link.has_attr("href") else "",
                    }
                )
    result["disclosures"] = disclosures

    # 5. 株式分割・併合
    splits = []
    split_table = table_after(find_section_h3(soup, "株式分割・併合"))
    if split_table:
        for row in rows_of(split_table):
            cols = cells(row)
            if len(cols) >= 2:
                desc = cols[1].text.strip()
                m = SPLIT_RE.search(desc)
                splits.append(
                    {
                        "code": code,
                        "date": cols[0].text.strip(),
                        "description": desc,
                        "old_shares": parse_int(m.group(1)) if m else None,
                        "new_shares": parse_int(m.group(2)) if m else None,
                    }
                )
    result["splits"] = splits

    # 6. 期末・中間期以外の権利日
    special_dates = []
    sd_table = table_after(find_section_h3(soup, "期末・中間期以外の権利日"))
    if sd_table:
        for row in rows_of(sd_table):
            cols = cells(row)
            if len(cols) >= 2:
                special_dates.append(
                    {
                        "code": code,
                        "date": cols[0].text.strip(),
                        "description": cols[1].text.strip(),
                    }
                )
    result["special_dates"] = special_dates

    # 7. 業績（h3の直後はdiv.overflow-x-auto > table）
    financials = []
    h3 = find_section_h3(soup, "業績")
    fin_table = h3.find_next("table") if h3 else None
    if fin_table:
        tbody = fin_table.find("tbody")
        for row in rows_of(tbody) if tbody else []:
            cols = cells(row)
            if len(cols) >= 9:
                period_text = cols[0].text.strip()
                financials.append(
                    {
                        "code": code,
                        "period": period_text,
                        "revenue": parse_int(cols[1].text),
                        "operating_income": parse_int(cols[2].text),
                        "ordinary_income": parse_int(cols[3].text),
                        "net_income": parse_int(cols[4].text),
                        "eps": parse_number(cols[5].text),
                        "total_assets": parse_int(cols[6].text),
                        "net_assets": parse_int(cols[7].text),
                        "equity_ratio": parse_number(cols[8].text),
                        "bps": parse_number(cols[9].text) if len(cols) > 9 else None,
                        "is_forecast": 1 if "予" in period_text else 0,
                    }
                )
    result["financials"] = financials

    # 8. 信用残
    margins = []
    h3 = find_section_h3(soup, "信用残")
    if h3:
        m_table = table_after(h3)
        as_of = ""
        if m_table:
            nxt = m_table.find_next_sibling()
            if nxt is not None:
                as_of = nxt.get_text(strip=True).replace("現在", "")
            ratio = None
            body_rows = []
            for row in rows_of(m_table):
                th = row.find("th")
                cols = cells(row)
                label = th.text.strip() if th else ""
                if label == "信用倍率" and cols:
                    ratio = parse_number(cols[0].text)
                elif label in ("一般信用", "制度信用", "合計") and len(cols) >= 4:
                    body_rows.append((label, cols))
            for label, cols in body_rows:
                margins.append(
                    {
                        "code": code,
                        "as_of_date": as_of,
                        "category": label,
                        "sell": parse_int(cols[0].text),
                        "sell_diff": parse_int(cols[1].text),
                        "buy": parse_int(cols[2].text),
                        "buy_diff": parse_int(cols[3].text),
                        "margin_ratio": ratio if label == "合計" else None,
                    }
                )
    result["margins"] = margins

    # 9. 過去5日の融資・貸株残高
    daily = []
    h3 = find_section_h3(soup, "過去5日の融資・貸株残高")
    d_table = h3.find_next("table") if h3 else None
    if d_table:
        tbody = d_table.find("tbody")
        for row in rows_of(tbody) if tbody else []:
            cols = cells(row)
            if len(cols) >= 12:
                daily.append(
                    {
                        "code": code,
                        "date": cols[0].text.strip(),
                        "fee": parse_number(cols[1].text),
                        "max_fee": parse_number(cols[2].text),
                        "days": parse_int(cols[3].text),
                        "loan_new": parse_int(cols[4].text),
                        "loan_repay": parse_int(cols[5].text),
                        "loan_balance": parse_int(cols[6].text),
                        "lend_new": parse_int(cols[7].text),
                        "lend_repay": parse_int(cols[8].text),
                        "lend_balance": parse_int(cols[9].text),
                        "net_balance": parse_int(cols[10].text),
                        "net_diff": parse_int(cols[11].text),
                    }
                )
    result["daily_lending"] = daily

    return result
