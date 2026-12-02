# gpulease

One GPU, several programs that want it: a model server, a training run, a
bench, a notebook. Without something between them, the second one to start
runs out of memory and crashes. gpulease is that something. Each program
asks for a lease with the memory it needs and a priority, waits until the
card has room, and gives the lease back when it ends.

It has no daemon and no dependencies: a SQLite file of leases, and
`nvidia-smi` for what the card really has free.

## Running a command

    gpu run --vram 14G --priority batch --expected 2h -- python train.py

`gpu run` waits until 14 GiB are free, starts `python train.py` with
`CUDA_VISIBLE_DEVICES` set, and ends the lease when the command exits. Its
exit code is the command's.

A long job can let others go first. With `--preemptable`, it is sent
SIGUSR1 (or `--signal TERM`) when a program of higher priority needs the
card. It should save a checkpoint and exit. With `--requeue`, `gpu run`
then queues it again and restarts it when there is room.

    gpu run --vram 14G --preemptable --requeue -- python train.py --resume

`gpu status` shows the card's memory and who holds or waits for it.

## From Python

```python
from gpulease.client import lease

with lease("embed", vram_mb=3_000, priority="interactive") as held:
    for batch in batches:
        run(batch)
        if held.should_yield():  # only asked of a preemptable lease
            break
```

## The rules

- Priorities, highest first: `person`, `interactive`, `batch`, `background`.
- A waiting lease rises one level for every ten minutes it waits, up to
  `interactive`. Only a person's lease is ever `person`.
- Leases are served strictly in order. If the first one does not fit, the
  ones behind it wait too, so a large job is not starved by small ones.
- Free memory is what `nvidia-smi` reports, minus what leases granted in
  the last minute asked for (their programs may not have allocated yet),
  minus 512 MiB kept back.
- Only a lease started with `--preemptable` is ever asked to give the card
  back, and only for a lease of higher priority. Nothing is killed.
- A lease ends when its process ends, however it ends.

## Settings

| variable | default | what it does |
|---|---|---|
| `GPULEASE_DIR` | `$XDG_STATE_HOME/gpulease` | where `leases.db` lives |
| `GPULEASE_CARD` | `0` | the card's index, also passed as `CUDA_VISIBLE_DEVICES` |
| `GPULEASE_SMI` | `nvidia-smi …` | a command printing `total, used` in MiB |

Without an install, `PYTHONPATH=gpu python -m gpulease` stands in for `gpu`.
It lives in prax's repository for now and imports nothing of prax.
