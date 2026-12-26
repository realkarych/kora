import pytest

from tests.api.personal_dag_support import (
    Scenario,
    api_capture,
    preparer,
    scenario,
    storage_dir,
)

__all__ = ["api_capture", "preparer", "scenario", "storage_dir"]


@pytest.mark.asyncio
async def test_nested_optional_join_skips_only_the_inactive_subtree(
    scenario: Scenario,
) -> None:
    body = """
    seed = node.transform(
        "seed", inputs=[Input("p", PARAMS)],
        op=Project([Copy("ids", "p.ids")]), output_schema=Ids,
    )
    x = node.transform(
        "x", inputs=[Input("s", seed.output)],
        op=Project([Constant("text", "x")]), output_schema=Note,
    )
    y = node.transform(
        "y", inputs=[Input("s", seed.output)],
        op=Project([Constant("text", "y")]), output_schema=Note,
    )
    z = node.transform(
        "z", inputs=[Input("s", seed.output)],
        op=Project([Constant("text", "z")]), output_schema=Note,
    )
    inner = branch(
        "inner", inputs=[Input("s", seed.output)], when="size(inputs.s.ids) == 1",
        then=y, otherwise=z,
    )
    branch(
        "outer", inputs=[Input("s", seed.output)], when="size(inputs.s.ids) == 0",
        then=x, otherwise=inner,
    )
    yz = node.transform(
        "yz", inputs=[Input("y", optional(y.output)), Input("z", optional(z.output))],
        op=Project([Coalesce("text", ["y.text", "z.text"])]),
        trigger_rule=TriggerRule.ONE_SUCCESS, output_schema=Note,
    )
    final = node.transform(
        "final",
        inputs=[Input("x", optional(x.output)), Input("yz", optional(yz.output))],
        op=Project([Coalesce("text", ["x.text", "yz.text"])]),
        trigger_rule=TriggerRule.ONE_SUCCESS, output_schema=Note,
    )
    """
    version = await scenario.deploy(body)

    first = await scenario.run_version(version, {"ids": []}, {})
    skipped = scenario.states
    second = await scenario.run_version(version, {"ids": ["a"]}, {})
    third = await scenario.run_version(version, {"ids": ["a", "b"]}, {})

    assert [first, second, third] == [{"text": name} for name in "xyz"]
    assert all(skipped[name] == "skipped" for name in ("inner", "y", "z", "yz"))
    assert scenario.states["yz"] == scenario.states["final"] == "succeeded"
