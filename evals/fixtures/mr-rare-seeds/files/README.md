# seedbank

The jars of a seed library, on the one computer at its desk. Members take seeds home in spring and
bring some back in autumn. Whoever has a login on that computer is a keeper.

- `python -m src.cli --home <folder> list` shows the jars.
- `hand-out`, `post` and `swap` are the three ways in which seeds leave the house.
- `move` and `decant` are the work at the bench: a jar gets another shelf, or fills a smaller one.
- `market <grams>` fills the packets for the spring market, one from each full jar.

Some jars hold the last seeds of a variety. `rare <jar>` marks such a jar, and from then on its seeds
leave the house only after a second keeper typed `agree <jar> <grams>`. That holds for one time.

`jars.json` has the jars and `ledger.txt` one line for everything that left. The marks are in
`rare.json`.
