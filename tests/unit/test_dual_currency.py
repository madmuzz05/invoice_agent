from baca_invoice.models.travel_document import TravelDocumentResult
from baca_invoice.utils.dual_currency import fix_foreign_amounts


def _agoda(**extra):
    data = {
        "doc_type": "receipt",
        "document_subtype": "hotel",
        "currency": "IDR",
        "total_payment": 450031,
        "subtotal": 26.86,
        "discount": -2.22,
        "items_purchased": [
            {"description": "Le Dian Hotel - Executive Single", "quantity": 1, "price": 24.64}
        ],
    }
    data.update(extra)
    return TravelDocumentResult.model_validate(data)


def test_usd_item_price_replaced_with_idr_total():
    result = _agoda()
    result = result.model_copy(update=fix_foreign_amounts(result))
    assert result.items_purchased[0].price == 450031
    assert result.items_purchased[0].quantity == 1
    assert result.subtotal == 450031
    assert result.discount == 0.0
    assert result.total_payment == 450031


def test_flight_invoice_line_item_and_ticket_price():
    result = TravelDocumentResult.model_validate({
        "doc_type": "invoice", "document_subtype": "flight", "currency": "IDR",
        "total_payment": 1_500_000, "ticket_price": 92.5,
        "line_items": [{"description": "CGK-SUB", "quantity": 1, "unit_price": 92.5,
                        "subtotal": 92.5}],
    })
    updates = fix_foreign_amounts(result)
    assert updates["line_items"][0].subtotal == 1_500_000
    assert updates["line_items"][0].unit_price == 1_500_000
    assert updates["ticket_price"] == 1_500_000


def test_idr_breakdown_left_untouched():
    result = _agoda(
        subtotal=480000, discount=-29969,
        items_purchased=[{"description": "Kamar", "quantity": 1, "price": 450031}],
    )
    assert fix_foreign_amounts(result) == {}


def test_multiple_items_or_documents_left_untouched():
    items = [
        {"description": "Kamar", "quantity": 1, "price": 400000},
        {"description": "Biaya layanan", "quantity": 1, "price": 2000},
    ]
    assert fix_foreign_amounts(
        _agoda(items_purchased=items, subtotal=402000, discount=0, total_payment=402000)
    ) == {}
    assert fix_foreign_amounts(_agoda(document_count=2)) == {}


def test_foreign_currency_document_left_untouched():
    assert fix_foreign_amounts(_agoda(currency="USD", total_payment=24.64)) == {}


def test_usd_subtotal_and_discount_cleared_even_if_item_is_idr():
    result = _agoda(
        subtotal=26.86, discount=2.22,
        items_purchased=[{"description": "Le Dian Hotel", "quantity": 1, "price": 450031}],
    )
    assert fix_foreign_amounts(result) == {"subtotal": 450031, "discount": 0.0}


def test_small_idr_discount_kept_when_nothing_foreign():
    result = _agoda(
        subtotal=452031, discount=2000,
        items_purchased=[{"description": "Kamar", "quantity": 1, "price": 450031}],
    )
    assert fix_foreign_amounts(result) == {}
