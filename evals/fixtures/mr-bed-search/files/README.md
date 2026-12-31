# greenfeed

Feeds the beds of a greenhouse. Each bed has its own valve, and gets a dose of plant food every so
many days: too early burns the roots, too late and the leaves turn yellow.

- `python -m src.nightly <folder>` runs at 02:00, from the system's timer. It feeds the beds whose
  turn it is.
- `python -m src.cli <folder> show` and `feed` are for the gardeners, on the panel at the door.
  The start of a name is enough, and accents and hyphens don't matter: `show pak` finds "Pak-choi".

The folder has `beds.json`, which the gardeners write (see `example/`), and `fed.json`, which the
program writes.
