"""Substrate ports: the seams between The Librarian's own scope and the bytes, extraction, search and
backup machinery it shares with document-bank style stores (Kata abte, umbrella 5zyd).

``ports`` declares the typed Protocols, ``values`` the value types they exchange, ``registry`` the named
backends and ``local_backup`` the first backend (``Backup``/``local``). The other ports are declared only
until their own Katas move the existing code behind them. Contract tests live in
``tests/substrate_contract.py``.
"""
