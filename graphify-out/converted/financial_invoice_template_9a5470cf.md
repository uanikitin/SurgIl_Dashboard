<!-- converted from financial_invoice_template.docx -->


Перечень работ выполненных в отчетный период / List of works performed during the reporting period





| СЧЁТ-ФАКТУРА / INVOICE
№ {{ invoice_no }} от {{ act_date }}
согласно Контракту № {{ contract_ref }} / to Contract № {{ contract_ref }}
на оказание услуг по оптимизации эксплуатации газовых скважин с применением твёрдых пенообразующих реагентов на скважинах месторождения Сургил |  |
| --- | --- |
| ИСПОЛНИТЕЛЬ / CONTRACTOR:
«UNITOOL» LLC
TIN 309222928
Kungrad district, Republic of Karakalpakstan,
Kungrad region, Azatliq MFY, G'a'rezsizlik street, house 11
Bank details:
В/а: 20208000905483697001
in OPERU JSCB «Kapitalbank»
Bank code: 00974
TIN: 203591761  OKPO: 17763371  OKED: 64190 | ЗАКАЗЧИК / CLIENT:
JV «Uz-Kor Gas Chemical» LLC
Republic of Uzbekistan, Republic of Karakalpakstan, Nukus city, Karatau,
G'arezsizlik MFY, To'rtko'l guzari street, building 121
Address of Tashkent office: 100128, Zulfiyakhonim str. 112
Tel/fax: +998-78-129-29-00. E-mail: info@uz-kor.com
Bank details:
B/a: 20214000904704378001 in CJSC «KDB Bank Uzbekistan» Tashkent
Bank code: 00842  OKONH: 11232  TIN: 300 829 145 |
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