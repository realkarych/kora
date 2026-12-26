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
        "seed", op="project", inputs={"p":"$params"},
        spec={"ids":"p.ids"}, output_schema=Ids,
    )
    branch(
        "outer", inputs={"s":seed.output}, when="size(inputs.s.ids) == 0",
        then=x, otherwise=inner,
    )
    inner = branch(
        "inner", inputs={"s":seed.output}, when="size(inputs.s.ids) == 1",
        then=y, otherwise=z,
    )
    x = node.transform(
        "x", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"x"}}, output_schema=Note,
    )
    y = node.transform(
        "y", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"y"}}, output_schema=Note,
    )
    z = node.transform(
        "z", op="project", inputs={"s":seed.output},
        spec={"text":{"literal":"z"}}, output_schema=Note,
    )
    yz = node.transform(
        "yz", op="project", inputs={"y":optional(y.output),"z":optional(z.output)},
        spec={"text":{"coalesce":["y.text","z.text"]}},
        trigger_rule="one_success", output_schema=Note,
    )
    final = node.transform(
        "final", op="project", inputs={"x":optional(x.output),"yz":optional(yz.output)},
        spec={"text":{"coalesce":["x.text","yz.text"]}},
        trigger_rule="one_success", output_schema=Note,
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
