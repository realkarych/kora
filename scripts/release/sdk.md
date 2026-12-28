# Kora Python SDK

Define and compile graphs of coding agents in Python 3.11 or later. Use the async client to deploy graphs and read results from a running Kora service.

Install with `uv add kora-ai` or `pip install kora-ai`. Select the same Python environment in your IDE.

```python
from pathlib import Path

from kora import Client, Graph, compile_graph
from kora.graph import graph, node

result = compile_graph(Path("graph.py"))
```

Start with an [example graph](https://github.com/realkarych/kora/blob/master/examples/support-topic/graph.py) or the [client guide](https://realkarych.github.io/kora/integrations/). Install the [CLI and service](https://realkarych.github.io/kora/install/) separately.
