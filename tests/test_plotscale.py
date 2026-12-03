import numpy as np

from dls_rga_process_tool.plotscale import log_display_range, mass_tick_spacing


def test_noise_is_cut_and_axis_starts_a_decade_below():
    rng = np.random.default_rng(0)
    y = rng.normal(0, 2e-12, 3200)
    y[1000:1010] = 5e-10  # a peak
    bottom, top, cut = log_display_range(y)
    assert bottom == -12 and top == -9
    assert 2e-12 < cut < 1e-11  # above nearly all noise, well below the peak
    assert (y > cut).sum() < 50


def test_fixed_minimum_is_the_cut():
    assert log_display_range(np.array([1e-9]), -12.0) == (-12.0, -9.0, 1e-12)


def test_empty_sweep():
    assert log_display_range(np.array([])) == (-12.0, -6.0, 1e-12)


def test_mass_labels_fit_the_width():
    assert mass_tick_spacing(100, 2500) == (2.0, 1.0)  # like EasyView full width
    assert mass_tick_spacing(100, 900)[0] == 5
    assert mass_tick_spacing(300, 600)[0] == 20
