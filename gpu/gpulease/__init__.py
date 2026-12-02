"""gpulease: who uses the GPU next, for every process on one host.

A lease names what asks, its priority, the memory it needs and how long it
expects to run; it is held for a ``with`` block or the life of a ``gpu
run`` command and ends with its process. No daemon and no dependency: a
SQLite file of leases, ``nvidia-smi`` for the card's memory, and the
policy in ``gpulease.policy``. It imports nothing of prax; prax is one of
its clients.
"""
