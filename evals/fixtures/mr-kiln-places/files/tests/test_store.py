from src.firings import Booking, Firing
from src.store import Store


def test_reload_reads_what_another_program_wrote(tmp_path):
    path = tmp_path / "firings.json"
    first, second = Store(path), Store(path)
    first.put(Firing(1, "2026-04-03", 4, (Booking("Ola", 3),)))
    first.save()
    assert second.firings() == []
    second.reload()
    assert second.firings() == first.firings()


def test_saving_leaves_no_other_file_behind(tmp_path):
    store = Store(tmp_path / "firings.json")
    store.save()
    assert [path.name for path in tmp_path.iterdir()] == ["firings.json"]
