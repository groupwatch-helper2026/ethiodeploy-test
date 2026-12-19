BET_LEVELS = {
    1: ("大单", "小双", 215),
    2: ("大双", "小单", 543),
    3: ("大单", "小双", 869),
    4: ("大双", "小单", 2195),
    5: ("大单", "小双", 3510),
    6: ("大双", "小单", 8867),
    7: ("大单", "小双", 14180),
    8: ("大双", "小单", 35823),
    9: ("大单", "小双", 57286),
    10: ("大双", "小单", 144722),
    11: ("大单", "小双", 231431),
}


def get_bet(level):
    if level not in BET_LEVELS:
        return None

    first, second, amount = BET_LEVELS[level]
    return f"{first}{amount} {second}{amount}"


def get_total(level):
    if level not in BET_LEVELS:
        return 0

    return BET_LEVELS[level][2] * 2


def update_level(level, won):
    if won:
        return 1, False

    if level == 11:
        return 1, False

    return level + 1, False
