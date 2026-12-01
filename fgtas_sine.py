#!/usr/bin/env python3
"""Coletor experimental do painel FGTAS/SINE de Caxias do Sul.

Consulta a página oficial, identifica a edição atual, baixa o PDF oficial e gera JSON.
Não acessa nem altera o banco de dados.
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader

PAGE_URL = (
    "https://caxias.rs.gov.br/servicos/desenvolvimento-economico/"
    "vagas-de-emprego-fgtas-sine"
)
ALLOWED_PDF_HOST = "gcpstorage.caxias.rs.gov.br"
CITY = "Caxias do Sul"
SOURCE = "FGTAS/SINE Caxias do Sul"
USER_AGENT = "BuscaVagasBot/0.1 (+respectful public job listing collection)"
MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_EDITION_OFFSET_DAYS = 7
JOB_START = re.compile(r"(?<!\d)(\d{7})\s*[–—-]\s*")
SALARY = re.compile(r"R\$\s*[\d.]+,\d{2}(?:\s*(?:A|À)\s*R\$\s*[\d.]+,\d{2})?", re.I)

MONTHS = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8,
    "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}
MONTH_PATTERN = (
    r"(janeiro|fevereiro|mar[cç]o|abril|maio|junho|julho|agosto|"
    r"setembro|outubro|novembro|dezembro)"
)


class CollectionError(RuntimeError):
    pass


def _client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/pdf,*/*"},
        timeout=30.0,
        follow_redirects=True,
    )


def _date_from_text(text: str) -> str | None:
    """Extrai a data da edição, aceitando ordinal (1º), 1o e dia numérico."""
    normalized = re.sub(r"\s+", " ", text).replace("\xa0", " ")
    patterns = (
        rf"Vagas\s+de\s+Emprego\s+para\s+(\d{{1,2}})\s*(?:º|°|o)?\s+de\s+"
        rf"{MONTH_PATTERN}\s+de\s+(\d{{4}})",
        rf"Vagas\s+de\s+Emprego\s+para\s+(\d{{1,2}})\s*(?:º|°|o)?\s*/\s*"
        rf"(\d{{1,2}})\s*/\s*(\d{{4}})",
    )

    match = re.search(patterns[0], normalized, re.I)
    if match:
        day, month_name, year = match.groups()
        month_key = unicodedata.normalize("NFD", month_name.lower())
        month_key = "".join(c for c in month_key if unicodedata.category(c) != "Mn")
        try:
            return date(int(year), MONTHS[month_key], int(day)).isoformat()
        except (ValueError, KeyError):
            return None

    match = re.search(patterns[1], normalized, re.I)
    if match:
        day, month, year = match.groups()
        try:
            return date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            return None

    return None


def find_latest_pdf(client: httpx.Client) -> tuple[str, str]:
    response = client.get(PAGE_URL)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    # A data da edição é a data do título "Vagas de Emprego para ...".
    # Não usar "Publicado dia ..." como substituta: são datas diferentes.
    page_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    edition_date = _date_from_text(page_text)

    # Alguns temas/CMS dividem o título em elementos. Tentar também os
    # cabeçalhos e textos individuais antes de declarar falha.
    if not edition_date:
        candidates = []
        for element in soup.find_all(["h1", "h2", "h3", "p", "div", "span"]):
            text = element.get_text(" ", strip=True)
            if text:
                candidates.append(text)
        for candidate in candidates:
            edition_date = _date_from_text(candidate)
            if edition_date:
                break

    if not edition_date:
        raise CollectionError(
            "Não foi possível identificar a data da edição no título oficial "
            "'Vagas de Emprego para ...'. A coleta foi interrompida por segurança."
        )

    # Preferir links identificados como painel/PDF. O domínio é validado
    # independentemente do texto do botão.
    candidates: list[tuple[int, str]] = []
    for anchor in soup.find_all("a", href=True):
        href = urljoin(PAGE_URL, anchor["href"].strip())
        parsed = urlparse(href)
        label = anchor.get_text(" ", strip=True).lower()
        label_normalized = unicodedata.normalize("NFD", label)
        label_normalized = "".join(
            c for c in label_normalized if unicodedata.category(c) != "Mn"
        )
        if (
            parsed.scheme != "https"
            or parsed.hostname != ALLOWED_PDF_HOST
            or parsed.username
            or parsed.password
        ):
            continue

        is_pdf_path = parsed.path.lower().endswith(".pdf")
        is_panel_link = any(word in label_normalized for word in ("painel", "download", "abrir no navegador"))
        if is_pdf_path or is_panel_link:
            priority = 0 if is_pdf_path else 1
            candidates.append((priority, href))

    if not candidates:
        raise CollectionError(
            "A página oficial apresentou a data da edição, mas nenhum link PDF "
            f"reconhecido no domínio permitido ({ALLOWED_PDF_HOST})."
        )

    candidates.sort(key=lambda item: item[0])
    return candidates[0][1], edition_date


def download_pdf(client: httpx.Client, url: str) -> bytes:
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != ALLOWED_PDF_HOST
        or parsed.username
        or parsed.password
    ):
        raise CollectionError("O PDF não pertence ao domínio oficial permitido.")

    chunks = []
    total = 0
    with client.stream("GET", url) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > MAX_PDF_BYTES:
                raise CollectionError("O PDF excedeu o limite de 20 MB.")
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data.startswith(b"%PDF"):
        raise CollectionError("O endereço oficial não retornou um PDF válido.")
    return data


def _pdf_text(pdf_bytes: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes), strict=False)
        if reader.is_encrypted:
            raise CollectionError("O PDF está protegido.")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except CollectionError:
        raise
    except Exception as exc:
        raise CollectionError(f"Falha ao extrair o texto do PDF: {exc}") from exc
    if len(text.strip()) < 500:
        raise CollectionError("O PDF não contém texto suficiente; pode exigir OCR.")
    return text


def _employment_type(text: str) -> str:
    upper = text.upper()
    if "JOVEM APRENDIZ" in upper or "APRENDIZ" in upper:
        return "Jovem aprendiz"
    if "ESTÁGIO" in upper or "ESTAGIO" in upper:
        return "Estágio"
    if any(term in upper for term in ("TEMPORÁRIA", "TEMPORARIA", "TEMPORÁRIO")):
        return "Temporário"
    if "FREELANCE" in upper:
        return "Freelance"
    return "Não informado"


def parse_jobs(pdf_bytes: bytes, edition_date: str, pdf_url: str) -> dict:
    text = re.sub(r"\s+", " ", _pdf_text(pdf_bytes)).replace("\u00a0", " ")
    starts = list(JOB_START.finditer(text))
    if len(starts) < 10:
        raise CollectionError(f"Foram encontrados apenas {len(starts)} códigos de vaga.")

    items = []
    seen = set()
    title_end = re.compile(
        r"\s+-\s*(?=(?:OBRIGAT[ÓO]RIO|N[ÃA]O\s+PRECISA|"
        r"VAGA\s+(?:DE|PARA|EXCLUSIVA|ACEITA|TEMPOR[ÁA]RIA)|TRABALHAR|"
        r"PARA\s+(?:TRABALHAR|ATUAR|AUXILIAR)|EMPRESA\s+BUSCA))",
        re.I,
    )

    for index, start in enumerate(starts):
        code = start.group(1)
        if code in seen:
            continue
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        block = text[start.end():end].strip(" -–—•")
        if not block:
            continue

        title_match = title_end.search(block)
        title = (block[:title_match.start()] if title_match else block[:100]).strip(" -–—")
        title = re.sub(r"\s+", " ", title).strip()
        if not title or len(title) > 120:
            continue

        salaries = list(SALARY.finditer(block))
        salary = salaries[-1].group(0).strip() if salaries else ""
        upper = block.upper()
        items.append({
            "source_id": code,
            "title": title,
            "company": "Confidencial (vaga intermediada pelo FGTAS/SINE)",
            "location": f"{CITY}, RS",
            "mode": "Presencial",
            "employment_type": _employment_type(block),
            "salary": salary,
            "description": block[:5000],
            "source": SOURCE,
            "source_document": "PAINEL PDF.pdf",
            "publication_date": edition_date,
            "valid_through": edition_date,
            "pcd_exclusive": "EXCLUSIVA PCD" in upper or "VAGA PCD" in upper,
            "no_experience_required": (
                "NÃO PRECISA DE EXPERIÊNCIA" in upper
                or "NAO PRECISA DE EXPERIENCIA" in upper
            ),
            "application_url": pdf_url,
            "application_instructions": (
                "Consulte a disponibilidade antes de se deslocar. Anote o código "
                "da vaga e dirija-se à agência FGTAS/SINE, Rua Bento Gonçalves, "
                f"1901, Centro, Caxias do Sul/RS. Painel oficial: {pdf_url}"
            ),
        })
        seen.add(code)

    if len(items) < 10:
        raise CollectionError(f"Foram extraídos apenas {len(items)} registros válidos.")

    count = re.search(r"oferece\s+(\d+)\s+vagas", text, re.I)
    return {
        "source": SOURCE,
        "city": CITY,
        "state": "RS",
        "publication_date": edition_date,
        "announced_openings": int(count.group(1)) if count else len(items),
        "job_records": len(items),
        "source_page": PAGE_URL,
        "source_document_url": pdf_url,
        "notes": (
            "Extraído do painel PDF oficial. Vagas anunciadas podem representar "
            "postos de trabalho; job_records representa códigos/registros."
        ),
        "items": items,
    }


def collect() -> dict:
    with _client() as client:
        pdf_url, edition_date = find_latest_pdf(client)
        today = datetime.now(ZoneInfo("America/Sao_Paulo")).date()
        edition = date.fromisoformat(edition_date)
        earliest_allowed = today - timedelta(days=MAX_EDITION_OFFSET_DAYS)
        latest_allowed = today + timedelta(days=MAX_EDITION_OFFSET_DAYS)

        if not earliest_allowed <= edition <= latest_allowed:
            raise CollectionError(
                f"A página oficial anuncia a edição de {edition_date}; "
                f"hoje é {today.isoformat()}. A coleta aceita somente edições "
                f"entre {earliest_allowed.isoformat()} e {latest_allowed.isoformat()} "
                f"(limite de {MAX_EDITION_OFFSET_DAYS} dias para trás ou para frente)."
            )

        pdf_bytes = download_pdf(client, pdf_url)
    return parse_jobs(pdf_bytes, edition_date, pdf_url)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--stdout", action="store_true")
    args = parser.parse_args()

    try:
        payload = collect()
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if args.stdout:
            sys.stdout.write(serialized)
        else:
            output = args.output or Path(
                f"fgtas_sine_caxias_{payload['publication_date']}.json"
            )
            output.write_text(serialized, encoding="utf-8")
            print(
                f"FGTAS/SINE: {payload['job_records']} registros; "
                f"{payload['announced_openings']} vagas anunciadas. Arquivo: {output}"
            )
        return 0
    except (httpx.HTTPError, CollectionError, OSError, ValueError) as exc:
        logging.error("Coleta FGTAS/SINE não concluída: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
    
