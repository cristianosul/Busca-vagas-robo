#!/usr/bin/env python3
"""Executa somente a publicação atual do FGTAS/SINE e grava os registros no Neon."""
from __future__ import annotations

import logging
import sys

from main import exclusive_database_job, init_db, sync_fgtas_live


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
        force=True,
    )
    logger = logging.getLogger("busca_vagas.fgtas_runner")

    try:
        logger.info("FGTAS/SINE: inicializando conexão com Neon.")
        init_db()

        with exclusive_database_job() as acquired:
            if not acquired:
                raise RuntimeError(
                    "FGTAS/SINE não executado: outra operação do banco está em andamento."
                )

            logger.info("FGTAS/SINE: consultando somente a publicação oficial atual.")
            result = sync_fgtas_live(allow_stale=False, save_json=True)

        logger.info(
            "FGTAS/SINE concluído: edição=%s; registros vistos=%s; novas vagas=%s.",
            result.get("edition_date") or "sem data",
            result.get("jobs_seen", 0),
            result.get("jobs_added", 0),
        )
        for error in result.get("errors", []):
            logger.warning("FGTAS/SINE: %s", error)

        if result.get("jobs_seen", 0) == 0:
            raise RuntimeError(
                "A coleta não retornou registros atuais; confira os logs da publicação."
            )

        return 0
    except Exception:
        logger.exception("FGTAS/SINE: falha na execução separada.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
