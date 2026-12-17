"""Dokumen dua mata uang (mis. receipt OTA "Total Charge IDR 517,755 (USD 28.46)").

Total diambil dalam IDR, tapi LLM kadang menyalin rincian dalam mata uang
asing (USD 28.46) ke item/subtotal sehingga tampil "28,46 IDR". Untuk dokumen
tunggal, item tunggal/subtotal/harga tiket yang kurang dari 1% total jelas
bukan rupiah → diganti total IDR; diskon/pajak/biaya asing → 0.
"""

from __future__ import annotations

from typing import Any

_FOREIGN_RATIO = 0.01
_MIN_IDR_TOTAL = 10_000


def _foreign(amount: float, total: float) -> bool:
    return 0 < amount < total * _FOREIGN_RATIO


def fix_foreign_amounts(result: Any) -> dict[str, Any]:
    """Update field TravelDocumentResult (dict kosong jika tidak berlaku)."""
    total = float(result.total_payment or 0)
    if (result.currency or "").upper() != "IDR" or total < _MIN_IDR_TOTAL:
        return {}
    if int(result.document_count or 1) > 1:
        return {}

    updates: dict[str, Any] = {}
    items = list(result.items_purchased)
    if len(items) == 1 and _foreign(items[0].price, total):
        updates["items_purchased"] = [items[0].model_copy(update={"price": total})]
    lines = list(result.line_items)
    if len(lines) == 1 and _foreign(lines[0].subtotal or lines[0].unit_price, total):
        quantity = lines[0].quantity or 1
        updates["line_items"] = [
            lines[0].model_copy(
                update={"unit_price": round(total / quantity, 2), "subtotal": total}
            )
        ]
    if _foreign(result.subtotal, total):
        updates["subtotal"] = total
    if _foreign(result.ticket_price, total):
        updates["ticket_price"] = total
    if not updates:
        return {}
    # Ada nominal asing → diskon/pajak/biaya kecil juga mata uang asing, bukan rupiah.
    for key in ("discount", "tax", "service_fee"):
        if _foreign(abs(getattr(result, key) or 0), total):
            updates[key] = 0.0
    return updates
