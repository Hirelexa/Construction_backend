# ruff: noqa: E501 - long prose lines and fixed SQL fragments
"""Procurement and accounts payable (RC5): setup, suppliers, sourcing, orders, stores, supplier bills,
payments and their analytics, for one project at a time.

Layout: ``contract.py``, ``ops.py`` and ``router.py`` are generated from the shared RC5 contract;
``common`` holds what every domain shares (the caller, previews, lifecycle, the document index, the
obligation projection, files and the RC4 adapters); each domain package (``sourcing``, ``orders``,
``payables``, ``insight``) owns its tables, repository and service.
"""
