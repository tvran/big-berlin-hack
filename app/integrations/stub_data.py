"""Canned data used ONLY when an integration runs in stub mode. Every response carries mode="stub (...)".
Facts here were checked by hand on the as_of date; live mode replaces them with Tavily results."""

AS_OF = "2026-11-28"

OFFICIAL_PAGES = [
    {
        "title": "Anmeldung einer Wohnung – Service Berlin",
        "url": "https://service.berlin.de/dienstleistung/120686/",
        "content": (
            "Wer eine Wohnung bezieht, muss sich innerhalb von zwei Wochen nach dem Einzug bei der "
            "Meldebehörde anmelden. Erforderlich: Personalausweis oder Reisepass, Anmeldeformular, "
            "Wohnungsgeberbestätigung (Einzugsbestätigung des Vermieters). Persönliche Vorsprache oder "
            "elektronische Anmeldung mit Online-Ausweis."
        ),
    },
    {
        "title": "Termin buchen – Service Berlin",
        "url": "https://service.berlin.de/terminvereinbarung/",
        "content": "Termine für Bürgerämter online buchen oder telefonisch über 115.",
    },
    {
        "title": "Bundesmeldegesetz § 17 Anmeldung, Abmeldung",
        "url": "https://www.gesetze-im-internet.de/bmg/__17.html",
        "content": (
            "Wer eine Wohnung bezieht, hat sich innerhalb von zwei Wochen nach dem Einzug bei der "
            "Meldebehörde anzumelden."
        ),
    },
    {
        "title": "Basiskonto - BaFin",
        "url": "https://www.bafin.de/DE/Verbraucher/Bank/Produkte/Basiskonto/basiskonto_node.html",
        "content": (
            "Jeder Verbraucher, der sich rechtmäßig in der EU aufhält, hat das Recht auf ein Basiskonto. "
            "Hierfür wird in der Regel ein amtlicher Ausweis benötigt. Oftmals verlangen Banken zusätzlich "
            "die Meldebescheinigung vom Bürgeramt."
        ),
    },
]
