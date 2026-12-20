"""The compose step's background removal reaches the frame's edges.

A sky slope (moonlight, haze) is a plane across the frame. The mesh model
alone holds its value in the outer half-box, so the slope survived there:
ngc2276 on 2026-10-22 came out with one edge clipped black and the other a
bright band. The plane goes first; the mesh handles the dome and leaves
galaxies and nebulae alone as before."""
import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")
from stacking import color_process as cp  # noqa: E402


def _field(slope=30.0, dome=12.0, sigma=4.0, seed=3):
    rng = np.random.default_rng(seed)
    h, w = 800, 1200
    y, x = np.mgrid[:h, :w]
    sky = 350 + slope * x / w - dome * (((x - w / 2) / w) ** 2 + ((y - h / 2) / h) ** 2) * 4
    galaxy = 60 * np.exp(-(((x - 900) ** 2 + (y - 120) ** 2) / (2 * 25.0 ** 2)))
    frame = (sky + galaxy + rng.normal(0, sigma, (h, w))).astype(np.float32)
    return frame, galaxy, sigma, sky


def _edge_residual(sub):
    h, w = sub.shape
    mid = sub[h // 4: 3 * h // 4]
    return (float(np.median(mid[:, : w // 10])), float(np.median(mid[:, 2 * w // 5: 3 * w // 5])),
            float(np.median(mid[:, 9 * w // 10:])))


def test_sky_plane_finds_the_slope_and_ignores_the_galaxy():
    frame, galaxy, sigma, sky = _field()
    plane = cp.sky_plane(frame)
    h, w = frame.shape
    tilt = float(np.median(plane[:, 9 * w // 10:]) - np.median(plane[:, : w // 10]))
    assert abs(tilt - 30.0 * 0.9) < 2.0            # the outer tenths' centres are 0.9 of the width apart
    # the surface follows the sky to the edges and the galaxy does not pull it up under itself
    assert np.abs(plane - sky)[::50, ::50].max() < 0.5 * sigma
    assert abs(plane[120, 900] - sky[120, 900]) < 0.5 * sigma


def test_background_removal_reaches_the_edges_and_keeps_the_galaxy():
    pytest.importorskip("photutils")
    frame, galaxy, sigma, sky = _field()
    sub = cp._remove_gradient(frame, 4)
    left, centre, right = _edge_residual(sub)
    # what is left at the edges is the dome's curvature in the outer half-box, well under half a sigma
    assert abs(left) < 0.4 * sigma and abs(right) < 0.4 * sigma and abs(centre) < 0.3 * sigma
    # the galaxy's peak survives (the mesh is coarse on purpose)
    assert sub[120, 900] > 0.9 * galaxy[120, 900]
    # without the plane the mesh alone left the edges a sigma off: this is the case the fix is for
    from astropy.stats import SigmaClip
    from photutils.background import Background2D, SExtractorBackground
    box = max(64, min(frame.shape) // 4)
    bare = (frame - galaxy).astype(np.float32)                  # the sky alone: slope, dome, noise
    old = bare - Background2D(bare, box_size=box, filter_size=3, sigma_clip=SigmaClip(sigma=3.0),
                              bkg_estimator=SExtractorBackground()).background
    l0, _, r0 = _edge_residual(old)
    assert r0 - l0 > 1.0 * sigma and l0 < -0.6 * sigma


def test_a_flat_sky_is_left_flat():
    pytest.importorskip("photutils")
    frame, galaxy, sigma, sky = _field(slope=0.0, dome=0.0)
    sub = cp._remove_gradient(frame, 4)
    left, centre, right = _edge_residual(sub)
    assert max(abs(left), abs(centre), abs(right)) < 0.2 * sigma


def test_edge_rolloff_is_taken_out_and_the_interior_is_untouched():
    pytest.importorskip("photutils")
    frame, galaxy, sigma, sky = _field()
    h, w = frame.shape
    x = np.arange(w, dtype=np.float32)
    rise = 8.0 * np.clip((x - 0.95 * w) / (0.05 * w), 0, 1) ** 2              # the flat's edge: +8 ADU in the last 5 %
    frame = (frame + rise[None, :]).astype(np.float32)
    sub = cp._remove_gradient(frame, 4)
    mid = sub[h // 4: 3 * h // 4]
    assert abs(float(np.median(mid[:, 98 * w // 100:]))) < 0.3 * sigma
    assert sub[120, 900] > 0.9 * galaxy[120, 900]
    # a nebula band across the whole width keeps its interior: only the outer tenth is touched
    y, xx = np.mgrid[:h, :w]
    band = 40 * np.exp(-((y - h / 2) ** 2) / (2 * 130.0 ** 2))
    rng = np.random.default_rng(9)
    neb = (sky + band + rng.normal(0, sigma, (h, w))).astype(np.float32)
    mesh_only = cp._remove_gradient(neb, 4)
    with_edge = cp._edge_rolloff(mesh_only)
    inner = (slice(h // 2 - 10, h // 2 + 10), slice(w // 4, 3 * w // 4))
    assert abs(float(np.median(with_edge[inner]) - np.median(mesh_only[inner]))) < 0.1 * sigma


def test_a_field_the_nebula_fills_keeps_its_nebula_and_its_dark_corner():
    # IC 405 Ha, 2026-12-20: the quadratic fitted the nebula, dived 4.4 ADU under
    # the sky in the one dark corner, and the subtraction left that corner as
    # bright as the object while taking two thirds of the object
    pytest.importorskip("photutils")
    rng = np.random.default_rng(11)
    h, w = 1200, 1800
    y, x = np.mgrid[:h, :w]
    sky = 20.0 + 1.5 * x / w                                           # a mild sky slope
    neb = 18.0 * np.exp(-(((x - 0.42 * w) / (0.33 * w)) ** 2 + ((y - 0.55 * h) / (0.4 * h)) ** 2))
    for cx, cy in ((300, 300), (700, 800), (1000, 500), (500, 1000)):  # structure: it is not a dome
        neb += 6.0 * np.exp(-(((x - cx) ** 2 + (y - cy) ** 2) / (2 * 90.0 ** 2)))
    frame = (sky + neb + rng.normal(0, 1.4, (h, w))).astype(np.float32)
    info = {}
    sub = cp._remove_gradient(frame, 4, info=info, name="Ha")
    assert info["sky_surface"]["Ha"]["rule"] == "floor_plane"
    assert info["fine_mesh"]["Ha"]["skipped"].startswith("mostly object")
    corner = float(np.median(sub[:150, -200:]))
    centre = float(np.median(sub[600:700, 700:800]))
    assert abs(corner) < 1.0                                           # the dark corner stays dark
    assert centre > 0.85 * float(np.median(neb[600:700, 700:800]))     # the nebula keeps its light
    # the rule before: the corner glows and the nebula is thinned
    old = cp._remove_gradient(frame, 4, object_floor=False)
    assert float(np.median(old[600:700, 700:800])) < 0.7 * centre
    # a galaxy on sky is untouched by the new rule
    field = _field()[0]
    info = {}
    a = cp._remove_gradient(field, 4, info=info, name="L")
    assert info["sky_surface"]["L"]["rule"] == "quadratic"
    assert np.array_equal(a, cp._remove_gradient(field, 4, object_floor=False))


def test_texture_dims_the_broad_glow_keeps_the_hue_and_lights_nothing():
    pytest.importorskip("cv2")
    h, w = 400, 600
    y, x = np.mgrid[:h, :w]
    glow = 0.35 * np.exp(-(((x - 250) / 260.0) ** 2 + ((y - 200) / 180.0) ** 2))   # broad
    ridge = 0.4 * np.exp(-((y - 200 - 30 * np.sin(x / 40.0)) ** 2) / (2 * 4.0 ** 2)) * (x < 450)
    lum = (glow + ridge).astype(np.float32)
    rgb = np.dstack([lum * 0.8, lum * 1.0, lum * 0.3]).astype(np.float32)          # green-gold
    rgb[60, 560] = 1.0                                                             # a star on empty sky
    out = cp.local_contrast(rgb, 0.8)
    assert np.array_equal(cp.local_contrast(rgb, 0.0), rgb)
    off = (slice(190, 210), slice(470, 500))                                       # glow, no ridge
    on = (200, 0)                                                                  # on the ridge
    before = rgb[on][1] / rgb[off][..., 1].mean()
    after = out[on][1] / max(out[off][..., 1].mean(), 1e-6)
    assert after > 1.3 * before                                                    # the ridge stands out
    assert abs(out[on][0] / out[on][1] - 0.8) < 0.02                               # the hue is kept
    assert out[:40, -40:].max() <= rgb[:40, -40:].max() + 1e-6                     # an empty corner stays empty
    assert out[60, 560, 1] > 0.9                                                   # the star keeps its light


def test_a_floor_plane_channels_black_is_under_zero_not_under_its_nebula():
    # IC 405 SHO, 2026-12-20: Ha's median is the nebula, 5 ADU above the sky the
    # floor plane left at 0; a black anchored there clipped the object and the
    # sky came out blue against O-III, whose black sat under its real sky
    pytest.importorskip("sep")
    rng = np.random.default_rng(5)
    neb = (6.0 + rng.normal(0, 1.4, (300, 400))).astype(np.float32)        # object everywhere
    sky = rng.normal(0, 1.4, (300, 400)).astype(np.float32)
    subbed = {"R": sky.copy(), "G": neb, "B": sky.copy()}
    plain = cp.sky_anchored_blacks(subbed, 0.5)
    told = cp.sky_anchored_blacks(subbed, 0.5, sky_surface={"G": {"rule": "floor_plane"},
                                                           "B": {"rule": "quadratic"}})
    assert plain["G"] > 4.0
    assert -1.5 < told["G"] < 0.0
    assert told["R"] == plain["R"] and told["B"] == plain["B"]
