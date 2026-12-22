"""Pruebas de la reindexación masiva desde Supabase (app/admin.py)."""
import asyncio

import pytest

from app import admin, property_service, state


def _filas():
    return [
        {"id": "a", "nombre": "Casa A", "datos": {"id": "a", "name": "Casa A"}},
        {"id": "b", "nombre": "Casa B", "datos": {"id": "b", "name": "Casa B"}},
        {"id": "x", "nombre": "Rota", "datos": {}},
    ]


def test_reindexa_cada_propiedad_valida_y_omite_las_rotas(monkeypatch):
    llamadas = []

    async def falso_guardar(prop, origen="admin"):
        llamadas.append((prop["id"], origen))

    async def falso_redeploy():
        llamadas.append(("redeploy", None))

    monkeypatch.setattr(property_service, "guardar_y_reindexar_property", falso_guardar)
    monkeypatch.setattr(admin, "_disparar_redeploy_sitio", falso_redeploy)
    asyncio.run(admin._correr_reindexacion(_filas()))
    assert llamadas == [("a", "reindexar"), ("b", "reindexar"), ("redeploy", None)]
    est = state.obtener_estado_importacion()
    assert est["corriendo"] is False and est["error"] is None and est["completadas"] == 3


def test_un_fallo_se_reporta_y_no_dispara_redeploy(monkeypatch):
    async def falla(prop, origen="admin"):
        raise RuntimeError("boom")

    redeploys = []

    async def falso_redeploy():
        redeploys.append(1)

    monkeypatch.setattr(property_service, "guardar_y_reindexar_property", falla)
    monkeypatch.setattr(admin, "_disparar_redeploy_sitio", falso_redeploy)
    asyncio.run(admin._correr_reindexacion(_filas()))
    est = state.obtener_estado_importacion()
    assert est["corriendo"] is False and "boom" in est["error"]
    assert redeploys == []
