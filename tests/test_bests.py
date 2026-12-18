from core.bests import parse_power, parse_runs


def test_power_curve_stops_at_the_ride_length_and_drops_spikes():
    payload = {"secs": [5, 60, 300, 1200, 3600],
               "curves": [{"id": "i1", "watts": [912, 480, 330, 280]},        # 40-min ride: no 1 h
                          {"id": "i2", "watts": [3100, 400, 0, None, None]}]}  # spike, no data
    assert parse_power(payload) == [("i1", 5.0, 912.0), ("i1", 60.0, 480.0), ("i1", 300.0, 330.0),
                                     ("i1", 1200.0, 280.0), ("i2", 60.0, 400.0)]


def test_power_ignores_durations_not_shown():
    assert parse_power({"secs": [1, 5], "curves": [{"id": "i1", "watts": [999, 900]}]}) == [("i1", 5.0, 900.0)]


def test_run_times_by_distance():
    payload = {"distances": [5000.0, 10000.0, 21097.5, 42195.0],
               "curves": [{"id": "i1", "secs": [1593, 3301]}, {"id": "i2", "secs": []},
                          {"id": "i3", "secs": [600]}]}   # 5k in 10 min: a GPS glitch
    assert parse_runs(payload) == [("i1", 5000.0, 1593.0), ("i1", 10000.0, 3301.0)]
