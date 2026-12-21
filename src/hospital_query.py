from pathlib import Path


from openpyxl import load_workbook


def load_hospital_rows(excel_path: Path):
    workbook = load_workbook(excel_path, read_only=True, data_only=True)
    try:
        headers, *rows = workbook.active.values
        rows = [row for row in rows if any(value is not None for value in row)]
        return [dict(zip(headers, row)) for row in rows]
    finally:
        workbook.close()


def hospital_query_to_text(product: dict) -> str:
    return str(product["Artikelbezeichnung"]).strip()
