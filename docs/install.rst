============
Installation
============

Install Life Model Canada from the fork checkout with Python 3.12 or newer.
In the commands below, ``python3`` should point to that interpreter. The virtual
environment commands use a POSIX shell.

.. code-block:: bash

    git clone https://github.com/RoLoTo/life-model-ca.git
    cd life-model-ca
    python3 -m venv .venv
    . .venv/bin/activate
    python -m pip install .

Run the guides from this checkout with the virtual environment active. The
distribution and console command are called ``life-model``. The import is
``life_model``.

Optional extras install from the same checkout. For example, install ``.[optimize]``
for Optuna or ``.[mcp]`` for MCP.

Build the documentation locally from the repository root.

.. code-block:: bash

    python -m pip install '.[docs]'
    sphinx-build -W -b html docs docs/_build/html

Open ``docs/_build/html/index.html``.
