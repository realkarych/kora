from pydantic import BaseModel

from kora import Graph
from kora.graph import PARAMS, Input, Runtime, node


class Data(BaseModel):
    value: int


class Verdict(BaseModel):
    outcome: str


class Receipt(BaseModel):
    destination: str
    dry_run: bool
    status: str
    intent_digest: str


@Graph(namespace="default", runtime=Runtime.LOCAL, params=Data)
def personal_extensions() -> None:
    read = node.step(
        "read",
        inputs=[Input("data", PARAMS)],
        output_schema=Data,
        sha256="54a4ce0ac24f4ce6de1aa98bb32060a8028c6c54d93dc05d857f8aa47d11ccd8",
        effect="read_only",
    )
    write = node.step(
        "write",
        inputs=[Input("data", read.output)],
        output_schema=Data,
        sha256="4a470558f953b721533fedb823865c684ff875dea2eac001dfbb54d164d9e439",
        effect="idempotent_write",
        secrets=["token"],
    )
    append = node.step(
        "append",
        inputs=[Input("data", write.output)],
        output_schema=Data,
        sha256="745301a89f0d1e8935f2cf68e728eb83a44b099f8778384307f805b66169f42b",
        effect="non_idempotent_write",
    )
    release = node.wait(
        "release",
        inputs=[Input("data", append.output)],
        event="confirmed",
        timeout_seconds=600,
        output_schema=Data,
    )
    check = node.evaluate(
        "check",
        inputs=[Input("data", release.output)],
        output_schema=Verdict,
        sha256="07ecbc2dc54401b99f5caf7e49a5dbebc021bd235ae712e23d38d4919c7053a9",
    )
    _publish = node.publish(
        "publish",
        inputs=[Input("review", check.output)],
        destination="confluence:reports",
        output_schema=Receipt,
    )
