<!-- converted from financial_act_template.docx -->


Перечень работ выполненных в отчетный период / List of works performed during the reporting period




| Акт приема-передачи выполненных работ 
№ {{ act_no }} от {{ act_date }}
согласно Контракту № 2/24-09 от 24.09.2024г. | Act of acceptance of rendered services 
# {{ act_no }} dated {{ act_date }}
in accordance with Contract no 2/24-09 dated 24.09.2024 |
| --- | --- |
| Мы, нижеподписавшиеся, представители заказчика СП ООО «Uz-Kor Gas Chemical» {{ header_customer }}, действующие на основании Устава, с одной стороны, и представитель подрядчика ООО «UNITOOL» {{ header_contractor }}, действующий на основании Устава, с другой стороны, составили настоящий Акт о том, что специалистами Исполнителя в период с {{ period_from }} по {{ period_to }} были выполнены следующие работы: | We, undersigned, representatives of Customer JV «Uz-Kor Gas Chemical» LLC {{ header_customer_en }}, on the one part, and representative of Contractor «UNITOOL» LLC {{ header_contractor_en }}, on the other part, have hereby executed this Act that specialists of Contractor have performed the following works during the period {{ period_from }} to {{ period_to }}. |
| № | № | Наименование работ / Name of work | № скважины/ well No | Период / 
Period | Единица / unit | К-во/ quantity | Цена за ед/ 
Price per unit | Стоимость работ/ 
Cost of work | НДС/VAT 12% | Стоимость работ с учетом НДС/ Cost work with excise tax and VAT |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 |
| {%tr for r in rows %} | {%tr for r in rows %} |  |  |  |  |  |  |  |  |  |
| {{ r.n }} | {{ r.n }} | {{ r.name }} | {{ r.well }} | {{ r.period }} | {{ r.unit }} | {{ r.qty }} | {{ r.price }} | {{ r.amount }} | {{ r.vat }} | {{ r.total }} |
| {%tr endfor %} | {%tr endfor %} |  |  |  |  |  |  |  |  |  |
| Всего/Total | Всего/Total | Всего/Total | Всего/Total | Всего/Total | Всего/Total | Всего/Total | Всего/Total | {{ total_amount }} | {{ total_vat }} | {{ total_with_vat }} |
| По результатам работ было принято следующее решение:
{{ decision_continue }} {{ decision_stop }}
Выполненные объёмы работ полностью удовлетворяют условиям Контракта. Стороны претензий и замечаний друг к другу не имеют. | Based on the results of the work, the following decision was made:
{{ decision_continue_en }} {{ decision_stop_en }}
The scope of work performed fully satisfies the terms of the Contract. The parties have no claims and comments to each other. |
| --- | --- |
| Общая стоимость работ по акту: {{ total_with_vat }} ({{ words_ru }}), в том числе НДС {{ total_vat }} ({{ vat_words_ru }}). | Total cost of work according to the act: {{ total_with_vat }} ({{ words_en }}), including VAT {{ total_vat }} ({{ vat_words_en }}).
. |
| SIGNATURES OF THE PARTIES | ПОДПИСИ СТОРОН |
| --- | --- |
| The Contractor (Исполнитель)


{%p for s in sign_contractor %}
________________________________
{{ s.name_ru }} ({{ s.name_en }})
{{ s.position_ru }} / {{ s.position_en }}


{%p endfor %} | The Customer (Заказчик)


{%p for s in sign_customer %}
________________________________
{{ s.name_ru }} ({{ s.name_en }})
{{ s.position_ru }} / {{ s.position_en }}


{%p endfor %} |