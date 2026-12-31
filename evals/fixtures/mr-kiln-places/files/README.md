# kilnbook

Books shelves in the kiln of a pottery club. A firing has a fixed number of shelves, and a member
takes one or more of them for their pots.

- `python -m src.desk <file> <command>` is for the desk: `list`, `book`, `cancel` and `move`.
- `python -m src.tablet <file>` runs all day on the tablet beside the kiln, where members book for
  themselves. Both programs run on the club's computer, under one login: the tablet is a screen.

Both use the same file, and can run at the same time. If one is just writing, the other waits up to
five seconds. The empty `.lock` file beside it belongs to that, so leave it there.
