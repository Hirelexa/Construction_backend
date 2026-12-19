from decimal import Decimal

from app.modules.sales.cost_sheet_calc import calculate_cost_sheet


def test_percentage_component_is_calculated_from_base_price() -> None:
    result = calculate_cost_sheet(
        area_sqft=Decimal("10"),
        floor_number=1,
        facing=None,
        base_rate_per_sqft=Decimal("100"),
        gst_percent=Decimal("0"),
        components=[
            {
                "code": "DISCOUNT",
                "label": "Percentage charge",
                "calc_type": "percent",
                "rate_or_amount": "10",
            }
        ],
    )

    assert result["lines"][1]["amount"] == "100.00"
    assert result["grand_total"] == "1100.00"
