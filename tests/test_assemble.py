"""Assembly checks using invented prose and heading fixtures."""

from __future__ import annotations

from belegwerk_pdf2multiview.assemble import _reads_as_prose

# Invented paragraphs mistaken for headings: lowercase fragments, a sentence stop,
# abbreviations inside prose, a copyright-shaped sentence and a bibliography-shaped row.
PROSE = [
    "den, erscheint der Messwert noch unter dem Bild eines kleinen Punktes, "
    "der in der erfundenen Tabelle den Namen Beispiel trägt.",
    "durch mehrere Versuche ausgeglichen. Das entspräche dem Stadium, das die "
    "erfundene Untersuchung als erste Messung beschreibt",
    "und brauchbar, eher eine gute Probe zu sein. Aber hier verändert sich der Wert.",
    "kleine Gruppe mit dem Namen A, die im erfundenen Versuch mit Gruppe B "
    "die einzelnen Beobachtungen vergleicht.",
    "Die Gruppe schließt an diese Beobachtung eine Erklärung an, die sich durchaus "
    "in den Rahmen der erfundenen Untersuchung fügt.",
    "»Beispielwerte« und »Messungen« die Tabelle ausfüllten. Mit anderen Worten "
    "wurde der erfundene Ablauf für alle Fälle wiederholt.",
    "Copyright © 2020 by Example Press, Inc. All rights to this invented "
    "example reserved.",
    "130. Example AB, Sample CD. Repeated measurements in an invented trial "
    "of a fictional instrument. Example Journal. 2020;12:456.",
]

# Invented headings retain the formats that the heuristic must protect.
HEADINGS = [
    "§ 5. Relations between the Measurement Plan and the Example Procedure",
    "1.3 What explains the variation between the invented measurements?",
    "Model comparison (or example likelihood, measurement function):",
    "9.2.2 Die Messgruppe – eine einzelne Probe oder mehrere Versuche?",
    "Measurement Variability: Revisiting the Structure and Function of an "
    "Invented Variable Predicting Repeated Experimental Observations",
    "3.3.2. Do slopes depend on the invented measurement condition?",
    "A Different Sample? Comparing Several Fictional Experimental Conditions",
    "10.2.5. Exploratory analyses of measurement differences",
    "a b s t r a c t",
    "Dipl. (+)",
    "erfundene Messung",
    "sample, condition",
    "1. Kapitel Von der Beobachtung zur Beispielmessung",
    "Erster Teil Erfundenes Versuchsmodell",
    "1. Experimentelle Anordnung: Vergleich mit einer Beispielbedingung",
    "Signale aus der Probe, in der wir die Messwerte erfasst haben",
    "19. August 2020. Für das Beispiel",
    "13.3.2.1 Messfehler und Wiederholungen",
    "",
]


def test_running_text_labelled_a_heading_is_not_one() -> None:
    for line in PROSE:
        assert _reads_as_prose(line), f"should read as prose: {line!r}"


def test_real_headings_are_never_withdrawn() -> None:
    for line in HEADINGS:
        assert not _reads_as_prose(line), f"is a real heading: {line!r}"


def test_recall_is_deliberately_given_up_on_ambiguous_endings() -> None:
    """Keep question and colon endings shared by prose and genuine headings."""

    assert not _reads_as_prose(
        "Das Ergebnis dieser erfundenen Messreihe lässt sich wie folgt zusammenfassen:"
    )
    assert not _reads_as_prose(
        "Was würden Sie darunter verstehen, wenn Sie sagen »Diese Probe entspricht "
        "der erfundenen Vergleichsbedingung«?"
    )
