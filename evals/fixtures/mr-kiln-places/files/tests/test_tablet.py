from src.firings import Firing
from src.store import Store
from src.tablet import Form


def test_the_form_books_or_says_why_not(tmp_path):
    store = Store(tmp_path / "firings.json")
    store.put(Firing(1, "2026-04-03", 4))
    form = Form(store, store.firing(1))
    assert form.title() == "Firing 1 on 2026-04-03, 4 free"
    assert form.send("Ola", 5) == "Sorry, firing 1 has 4 free shelves."
    assert form.send(" Ola ", 4) == "See you on 2026-04-03, Ola."
