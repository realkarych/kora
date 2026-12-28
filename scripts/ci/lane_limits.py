import sys

MAXIMUM_LANES = 64
FALLBACK_LANES = 26
UBUNTU_PYTHON_FLOOR = "ubuntu-24.04-3.11.18"
UBUNTU_LANE_LIMITS = {UBUNTU_PYTHON_FLOOR: 88, "ubuntu-24.04-3.15.3": 88}
UBUNTU_MAXIMUM_LANES = max(UBUNTU_LANE_LIMITS.values())


def general_lane_limit(key: str) -> int:
    if key == "macos-15-3.11.18":
        return MAXIMUM_LANES
    return UBUNTU_LANE_LIMITS.get(key, FALLBACK_LANES)


def general_lanes(count: int) -> tuple[str, ...]:
    return tuple(f"general-{index}" for index in range(1, count + 1))


if __name__ == "__main__":
    system, python, lane = sys.argv[1:]
    if system not in ("ubuntu-24.04", "macos-15"):
        sys.exit(1)
    sys.exit(int(lane not in general_lanes(general_lane_limit(f"{system}-{python}"))))
