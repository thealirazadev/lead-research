"""The lead team's migration history (see teamcore.schema). ``HISTORIES`` is everything
``lead-research db`` manages: the core's tables, then the CRM's."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import MetaData

from teamcore.schema import CORE, Migrations


def _metadata() -> Sequence[MetaData]:
    from . import crm

    return (crm.metadata,)


LEADS = Migrations("lead_research", Path(__file__).resolve().parent / "migrations", _metadata)
HISTORIES = (CORE, LEADS)
