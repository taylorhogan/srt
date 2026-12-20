"""Multi-filter colour processing: stack each channel, combine, stretch.

Backs the webchat ``process <dso> <recipe>`` command. Recipes:

    LRGB    R->R  G->G  B->B, with L substituted as luminance
    HALRGB  LRGB plus the Ha EXCESS (Ha minus its continuum share of R) added
            into R and L, so HII regions get redder AND brighter (see HA_GAIN)
    HOO     Ha->R, O-III->G and B      (H-alpha region palette)
    HSS     Ha->R, S-II->G and B       (HOO with S-II for O-III)
    SHO     S-II->R, Ha->G, O-III->B   (the "Hubble" palette)

Two things here are not obvious and were both learned the hard way on sh2-92:

1. Every filter registers to ONE shared reference frame. Stacking each filter
   against its own reference leaves the channels offset by however far the mount
   drifted between them, and nothing downstream recovers it.

2. Channels are stretched on a SHARED ADU scale, not normalised individually.
   The whole point of a palette is the ratio between channels; scaling each to
   its own range destroys exactly that. Normalising by each channel's *noise* is
   the same mistake in a subtler form — on sh2-92 it handed O-III a 1.6x boost
   (its noise is 0.68 ADU against Ha's 1.10) and turned every continuum star cyan.

   The one deliberate exception is the palette gain (`gain=`, since
   2026-10-28): an explicit, logged scaling of a palette's filters, asked for
   by name, because the "classic" Hubble palette IS each channel stretched to
   its own range and a true-ratio SHO of an HII region is simply green (Ha is
   3-5x S-II and O-III). See PALETTE_GAIN.
"""

import logging
import os
import sys
from functools import lru_cache
from pathlib import Path
from datetime import datetime, timezone
from typing import Callable, Optional

import numpy as np
from scipy.ndimage import gaussian_filter1d

if __package__ is None or __package__ == "":
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if project_root not in sys.path:
        sys.path.insert(0, project_root)

_logger = logging.getLogger(__name__)

# channel -> filter, per recipe. "L" is luminance, applied after the RGB blend.
RECIPES: dict[str, dict[str, str]] = {
    "LRGB": {"R": "R", "G": "G", "B": "B", "L": "L"},
    "HOO":  {"R": "Ha", "G": "O-III", "B": "O-III"},
    "SHO":  {"R": "S-II", "G": "Ha", "B": "O-III"},
    # HSO is SHO with R and G swapped. Which reads better is set by the
    # relative channel strengths, not by taste: on NGC 6888 the nebula measures
    # Ha 4.20 ADU, S-II 2.62 (0.62 of Ha), O-III 0.36 (0.09). SHO therefore puts
    # the strongest channel in green and renders yellow-green; HSO puts it in
    # red and renders warm. Both are honest — compose holds one brightness scale
    # across channels so their ratio survives — so the choice is which channel
    # you want carrying the image.
    "HSO":  {"R": "Ha", "G": "S-II", "B": "O-III"},
    # HSS is HOO with S-II in O-III's place (owner, 2026-11-18, IC 405:
    # "hss forget o"): a two-filter palette for a field whose O-III is
    # thin. Ha-only light renders red, Ha+S-II toward pink and white.
    "HSS":  {"R": "Ha", "G": "S-II", "B": "S-II"},
    # HA is a fifth ROLE, not a primary: _prepare turns it into an emission
    # map and folds that into R and L before anything is stretched. The raw
    # Ha stack and the excess map are still exported beside the primaries.
    "HALRGB": {"R": "R", "G": "G", "B": "B", "L": "L", "HA": "Ha"},
}

# FITS FILTER values vary by capture software; match on a squashed form.
_ALIASES: dict[str, tuple[str, ...]] = {
    "Ha":    ("HA", "HALPHA", "H-ALPHA", "HALFA"),
    # "O2" is what the 2024-era capture software wrote for O-III, and the whole
    # archive on /media/taylor/cdk17 uses it. Identified 2026-08-21 from focus
    # position, which tracks wavelength: O2 focuses at 71909, between B (72053,
    # 445nm) and G (71888, 530nm), exactly where a 500nm filter belongs — while
    # Ha and S-II sit far off at 71432 and 70682. Before this entry those frames
    # were invisible to every path that resolves a filter, so an HOO or SHO
    # process on that data rendered a one-channel image and looked like it
    # worked. 122 O-III frames on NGC 6888 alone.
    "O-III": ("OIII", "O3", "O-III", "OXYGEN3", "O2"),
    "S-II":  ("SII", "S2", "S-II", "SULFUR2"),
    "L":     ("L", "LUM", "LUMINANCE", "LUMA", "CLEAR"),
    "R":     ("R", "RED"),
    "G":     ("G", "GREEN"),
    "B":     ("B", "BLUE"),
}

# The black point is a PERCENTILE of the channel, not a fixed multiple of sky
# noise. A constant "median + k sigma" cannot suit both kinds of target: it
# clips a fixed fraction of a *Gaussian*, so on a field that is mostly empty sky
# it crushes most of the frame. At the old 0.8 sigma, abell2151 rendered with
# over half its pixels at exactly zero — the intracluster light was thrown away,
# and the hard-stretched grain left around the bright parts was convincing
# enough to be mistaken for satellite trails. A percentile clips the same share
# of pixels whatever the target, so a sparse cluster and a nebula that fills the
# frame both keep their faint end.
BLACK_PCT = 65.0     # share of pixels that go to black
WHITE_PCT = 99.0
SOFTENING = 0.025
EDGE_CROP = 0.02     # dithered border where not every frame contributed
# Ceiling on the LRGB luminance rescale. The blend divides by the RGB
# luminance, which is near zero in the background — with the old high black
# point those pixels were already clipped to nothing, but a lower black point
# lets them through and the division amplifies their noise into colour speckle.
MAX_LUM_BOOST = 3.0
# Large-scale background model, subtracted per channel before stretching.
# Without flats the frame carries a vignetting dome comparable in size to the
# signal itself; the old crushing black point hid it, and lowering the black
# point simply revealed it as a bright blob covering most of abell2151. Sky
# gradients do the same on flat-corrected data. The mesh is coarse on purpose —
# big enough that cluster galaxies and nebulosity are not absorbed into it.
SUBTRACT_BACKGROUND = True
BG_MESH_FRACTION = 4      # mesh boxes across the short axis
# The residual mesh (2026-11-16): the sky left at the 100-500 px scale after the
# surface, the coarse mesh and the edge roll-off -- flat-field residuals and
# sky glow structure, +/-1.2 ADU on ngc2276 against a black 1.5 ADU under the
# sky, so patches of the field clipped black and the rest sat on the foot of
# the stretch as blotches. Fitted on FINE_MESH_PX boxes with the extended
# light masked out (cores found on the plane smoothed to FINE_MESH_SMOOTH_PX,
# each grown by its tier's skirt, FINE_MESH_TIERS) and interpolated across the
# masked boxes, so a galaxy's halo is not read as sky. Skipped, and said so, when the mask covers more
# than FINE_MESH_MAX_OBJECT of the field, or when the field's median sits
# FINE_MESH_MAX_ABOVE_FLOOR pixel sigmas above its own sky floor: a nebula
# filling the frame IS the signal, and a mesh this fine would flatten it.
FINE_MESH_PX = 256
FINE_MESH_SMOOTH_PX = 32
FINE_MESH_STAR_PX = 72            # a median this wide removes the stars from the core-finding plane
FINE_MESH_TIERS = ((2.0, 64), (5.0, 300), (20.0, 600))   # (pixel sigmas above the sky, skirt grown in px)
FINE_MESH_MAX_OBJECT = 0.5
FINE_MESH_MAX_ABOVE_FLOOR = 1.5   # ...or when the smoothed plane's median is this many pixel sigmas above its 2nd percentile
# Measured trade-off on synthetic fields (dome 40x sky noise, nebula filling the
# middle third).  Mesh 8 flattens the dome best but absorbs 30-45% of a large
# nebula; mesh 3 leaves the nebula untouched but barely dents the dome.  Mesh 4
# with black at p65: cluster saturation 3.4%, nebula centre retained 94%.

# Average-neutral SCNR strength, 0..1. Off by default: it is the right move on
# LRGB and a matter of taste on SHO, but on HOO it actively destroys the palette
# (see _scnr), so it has to be asked for rather than assumed.
SCNR_AMOUNT = 0.0

# Deconvolution before the stretch: 0 = off. ON by default since 2026-10-19.
# Since the afternoon of 2026-10-21 the method is `learned` (nn/deblur_model
# via stacking/deblur.deblur_channels): the luminance through the network
# trained on re-blurred stacks of this telescope, by the field's own kernel,
# flux conserved by construction; the colour planes are left as stacked.
# Measured on the three holdout galaxies (docs/LEARNED_DEBLUR_PLAN.md): stars
# 7.5 -> ~4 px with no rings, 96-98 % of the flux kept, the galaxy improved
# at every scale; chosen by the owner by eye on ngc6946 and ngc1961. The
# iteration count only matters to the RL methods: method=starless (the
# default 2026-10-19 to 10-21) takes the stars off, RL40s what is left and
# puts the stars back as imaged -- 40 because the stars converge in 8-15 but
# the galaxies need 40 (ngc7320's nuclei 12.4 -> 6.7 px FWHM). On a denoised
# stack the order is stack, denoise, deblur; the other way round was
# measured worse (deblur module doc), and the learned model sharpens noise on
# a raw stack, so it is not optional for it.
DEBLUR_ITERS = 40
# method=rl is the earliest form, RL on the whole luminance with the stars in
# (stacking/deblur: sky out, non-clipping floor, dark clamp at the local sky,
# signal-only blend, spikes fitted off star by star, azimuthal kernel). It
# sharpens the stars too but on a denoised stack every bright star paid for
# it with a halo, moat, ring or notch in turn (2026-10-09 to 10-18); kept for
# comparison, as is starless.
DEBLUR_METHOD = "learned"
# `dering=sky` (default) lets a star's halo drain down to the local sky mean
# and no further, which conserves flux and is what a kernel with a measured
# wing needs: the wing cannot drain under `dering=input`, which holds every
# pixel at or above its input and leaves the halo standing under a brighter
# core. ngc2146 L 2.26" -> 1.44" at deblur=15 with no halos or rings.
DEBLUR_DERING = "sky"

# Star white balance, "none" or "stars". The channels are stretched on a
# shared scale so their MEASURED ratios survive into the picture -- which is
# right, but those ratios are the instrument's (filter widths, QE), not the
# sky's, and on m33 they came out yellow-green where the arms are blue-white.
# "stars" scales R and B so the median star in the field is neutral: the
# standard "average field star = white" reference, measured with aperture
# photometry and a local sky annulus so stars on the galaxy do not carry its
# light. G and L are never touched -- this is hue, not brightness. Off by
# default because HOO and SHO are palettes, not colour, and must not be
# balanced.
WHITE_BALANCE = "none"
STAR_WB_MIN_STARS = 20
STAR_WB_MAX_STARS = 300
STAR_WB_THRESH_SIGMA = 10.0
STAR_WB_MAX_NPIX = 600
STAR_WB_EDGE_PX = 40

# --- HALRGB: how much Ha excess goes into R and L ---------------------------
#
# An Ha filter still passes continuum: a star is (bandwidth ratio) as bright
# in Ha as in R, roughly 5%. Adding the Ha stack straight into R therefore
# reddens every star and the whole galaxy disk, not the HII regions. So first
# the continuum share is measured — the median Ha/R ratio over the brightest
# R pixels, which are stars and galaxy body, with HII regions a minority that
# the median ignores — and only the EXCESS, max(Ha - ratio*R, 0), is blended.
# The excess is line emission in Ha-frame ADU. A line photon lands in R at
# (almost) the same ADU it lands in Ha, so gain 1.0 counts the emission twice
# in R: the contrast of an HII region against the disk doubles. It goes into
# L at the same gain, because LRGB takes brightness from L and an excess in
# R alone would only change hue — HII regions would turn red without getting
# brighter, the classic complaint about HaRGB done as a hue-only blend.
# `ha=` on the process/movie command sets the gain; 0 makes HALRGB = LRGB.
HA_GAIN = 1.0
HA_CONTINUUM_TOP_PCT = 98.0   # R pixels above this percentile define the ratio
HA_CONTINUUM_MIN_PIX = 500    # fewer than this and the top slice is widened

# --- palette gain: toning a narrowband filter up or down, on purpose ---------
#
# compose holds one brightness scale across the channels so a palette shows
# the real ratio between the lines. On an HII region that ratio is Ha >> S-II,
# O-III (IC 410, 2026-10-28: S-II 0.2-0.3 of Ha, O-III 0.3-0.5), so a
# true-ratio SHO is green with a little blue, and the gold-and-blue "Hubble"
# look people expect is only reachable by scaling Ha down. `gain=` does that
# and nothing else, on the background-subtracted planes before the shared
# white point is found, so the per-channel exports show the scaled planes:
#   gain=Ha:0.4            Ha at 0.4x; several as Ha:0.4/O-III:1.5 (`/`, since
#                          `,` is the sweep separator on the process command)
#   gain=hubble            every palette filter scaled so its nebula level
#                          matches the strongest filter's: the classic
#                          palette, each channel on its own range. The level
#                          is PALETTE_LEVEL_PCT (90) of the plane's block
#                          medians (PALETTE_LEVEL_BLOCK px squares), NOT of
#                          the pixels: a high pixel percentile is the stars,
#                          which are continuum and the same in every
#                          narrowband filter, and equalising them does
#                          nothing (IC 410, first try: 1.00/1.02/1.04). A
#                          32 px block median is blind to a 4-8 px star. And
#                          p90 of the blocks, not p99.5: the top half percent
#                          is the brightest knot, which on IC 410 is the
#                          O-III-strong rim, so O-III was lifted to match Ha
#                          there (x1.75) and S-II only x2.4, and the tadpoles
#                          stayed green; p90 is the body of the nebula
#                          (S-II x3.6, O-III x1.7: tadpoles gold, rim
#                          cyan-white, the look this palette is asked for).
#                          A factor is capped at PALETTE_GAIN_MAX so a filter
#                          with no nebula in it (level at the noise) cannot
#                          be scaled to noise. The factors are measured on
#                          the raw set, logged, and pinned on the denoised
#                          and learned composites (_prepare's info). The
#                          shared white is taken before the gain (see
#                          _prepare), so the gain never darkens the picture.
# Palettes only (HOO/SHO/HSO): LRGB and HALRGB are colour, and a per-filter
# gain there is a white balance done wrong. The stars do NOT take the gain
# (since the afternoon of 2026-10-28): they are continuum, the same in every
# filter, and scaling R and B lifted every one of IC 410's stars to magenta.
# Each scaled plane's stars are lifted off a smooth fill (star_mask discs
# over the block-median background, PALETTE_FILL_BLOCK) before the gain and
# put back as imaged, so a star keeps the colour the plain palette gives it
# and the nebula under its disc takes the gain with the rest.
PALETTE_GAIN = None
PALETTE_FILL_BLOCK = 16
PALETTE_PROTECT_STARS = True
# What a star gets under the gain. "neutral" (default since the afternoon
# of 2026-10-28): its light above the fill averaged over the planes and put
# back the same in every channel, so it is white at the palette's
# brightness. "imaged" puts each plane's own star light back: in SHO that
# is magenta even without a gain, because a star is FAINTER through the Ha
# filter (its own Ha absorption line sits in the band) than through S-II
# and O-III, and Ha is the green channel; the owner's "stars remain
# magenta" after the first fix was this. "none" lets the stars take the gain.
PALETTE_STAR_MODE = "neutral"
# The gain's star mask is wider and deeper than stars=rgb's: a 300 s
# narrowband star's halo reaches ~20 px (IC 410, Ha: 34 ADU above the fill
# at 10 px, gone by 20-30) and the faint stars sit at 3-5 sigma, and every
# one left outside the mask comes out magenta. 3 sigma, 5x the isophotal
# size, 90 px at most.
PALETTE_STAR_THRESH_SIGMA = 3.0
PALETTE_STAR_RADIUS_A = 5.0
PALETTE_STAR_MAX_RADIUS_PX = 160.0   # the brightest star's halo (Melotte 15: 108 px at 1 ADU)
PALETTE_STAR_MAX_NPIX = 20000
PALETTE_STAR_MIN_PEAK_FLUX = 0.008   # compactness: a point, not a knot (see star_mask); stars 0.011+
# The faint stars are found on the DENOISED planes when the render has them
# (apply_palette_gain(quiet=)): at 3 sigma of the raw sum Melotte 15 gave
# 2614 stars and every fainter one took the x4 S-II gain and came out as a
# red speck over the whole field ("many red stars", 2026-10-28); the
# denoised sum, a tenth of the noise, gives 7360. The two lists are joined,
# not swapped: 8-14 of the raw's 60 brightest fall out of the denoised pass
# (the quiet isophote outgrows the size limit, see below), and the discs
# of the denoised pass are sized from the RAW floor, or every star is a
# decade brighter and the discs cover 40 % of the field (10 % joined).
PALETTE_STAR_MATCH_PX = 4.0          # a denoised find this close to a raw find is the same star
PALETTE_STAR_FEATHER_MAX_PX = 24.0   # the skirt is 0.6 r, which on a 145 px halo disc is 87 px
# The stars are found ONCE, on the raw set, and the same discs are pinned on
# the denoised and learned sets (info["palette_stars"]): found again on a
# denoised plane, whose noise is a fraction of the raw's, a bright star's
# 3-sigma isophote outgrew the size limit, the star fell out of the mask,
# the fill under it was its own halo, and the gain painted a magenta blob
# the size of the halo (IC 410, 2026-10-28). Same rule as the factors and
# the white balance: a series shares one measurement.
PALETTE_LEVEL_PCT = 90.0
# The gain is for the nebula, and the nebula is smooth: the plane is split
# at this scale (gaussian sigma, px; 0 scales the whole plane) and only the
# smooth part takes the factor, the small-scale residual keeping its native
# amplitude. Scaling the whole plane scaled its noise too: at x3.9 the S-II
# sky noise on IC 410 was 4.5 ADU against Ha's 1.0 on a white of 112, and
# every 2-3 sigma excursion was a red dot, 8900 of them at full resolution
# ("why are some stars red", 2026-11-01; 6890 of the 6982 outside the star
# mask had no star under them). 3 px is under the PSF (kernel ~7 px FWHM),
# so a knot the PSF can resolve keeps most of its gain; a point does not,
# but a point is a star, and the stars are the mask's.
PALETTE_GAIN_SMOOTH_PX = 3.0
# The quiet (denoised) star pass runs twice, on the planes' sum as it is
# and on the sum flattened by a local background of this mesh (px; sep's
# sigma-clipped box medians, no median filter over the boxes: the 3x3 one
# flattens a nebula peak and leaves every star on it standing on a hill,
# one object), and the two lists are joined. At 3 sigma of the denoised
# noise (0.11 ADU on IC 410) the nebula itself is one object and the plain
# pass swallows the faint stars on it (a 6 sigma star 20 px from a disc
# had none); the flattened pass finds those but merges a star with a close
# neighbour that the plain pass kept apart (a 1132 px object, cut), so
# neither replaces the other. Measured on IC 410's red stars outside the
# mask: plain 390 of 436 (3197 discs joined), plain + 32 px 414 (8527),
# plain + 16 px 421 (15157); every disc is fill under a neutral star.
PALETTE_QUIET_BKG_PX = 32
PALETTE_LEVEL_BLOCK = 32
PALETTE_GAIN_MAX = 6.0
# The gain's noise knee (apply_palette_gain(knee=), in sigmas of the SMOOTH
# part's own sky scatter; 0 is off, today's behaviour). The smooth-only gain
# leaves the pixel noise alone but scales everything at 3 px and above,
# and the smooth part of a sky has noise too: on IC 405 (2026-11-18) the
# O-III plane's nebula level was 0.08 ADU against a smooth-sky scatter of
# 0.12, the gain hit its x6 cap, and every 20-50 px excursion of the O-III
# sky came out as a blue blotch, the S-II's (x2.8) as red ones, and the
# whole empty sky purple. With a knee the smooth signal takes the factor
# weighted by s^2 / (s^2 + t^2), t = knee x that scatter (1.4826 x MAD of
# the smooth plane outside the star discs): the nebula body, many t up,
# takes the full gain; the sky, within t, keeps its native amplitude; a
# channel whose nebula sits at its own noise stays faint, which is what it
# is. The weight is read off the plane smoothed to PALETTE_GAIN_KNEE_PX
# (normalised, the star discs left out), not the 3 px smooth part: the
# structure that mottles a gained sky lives at 16-64 px (IC 405, 64 px
# block medians: 0.05-0.07 ADU rms in every channel, a tenth of the black
# offset, half of it after x6), and at 16 px the photon noise has averaged
# down to where a knee a few sigma up still sits well under the nebula (a
# 3 px knee that cleared the mottling, 4 sigma, also took the S-II body
# from x2.8 to x1.4). The thresholds are measured on the raw set and pinned
# on the series (info["palette_knee"], {role: t in ADU}), because the
# denoised planes' scatter is a fraction of the raw's. tone=hubble turns
# it on (TONE_HUBBLE).
PALETTE_GAIN_KNEE_SIGMA = 0.0
PALETTE_GAIN_KNEE_PX = 16.0

# --- tone: the finish on a composed palette (tone=hubble, 2026-11-18) -------
#
# A true-ratio SHO with the Hubble gain is still three narrow lines mapped
# straight to red, green and blue: Ha is green, the sky sits at the routine's
# 5 % grey, and the saturation is whatever the lines give. The published
# "Hubble palette" pictures people compare it with are that mapping plus a
# finish, which the owner asked for by IC 405 beside another imager's
# (2026-11-18): the green taken out (SCNR, average-neutral, so an Ha-only
# region goes brown-gold and an Ha+O-III region teal), the yellow-greens
# pulled toward gold (hue_pull: hues within TONE_HUE_WIDTH of
# TONE_HUE_CENTER move TONE_HUE_PULL of the way to TONE_HUE_TARGET; red and
# blue are not touched, grey has no hue to move), the sky lifted to a
# quiet grey (a pedestal per channel on the stretched image that puts each
# channel's p20 at TONE_HUBBLE["sky"], so the sky is neutral by construction:
# the channels' local skies sit 0.05-0.1 ADU apart after the subtraction,
# 10-15 % of the black offset, and the routine's one shared offset leaves
# a magenta sky on IC 405 even with no gain; 0 leaves the routine's black),
# the midtones brought up to TONE_HUBBLE["mid"] (one gamma on every channel
# so the field's median luminance lands there; only ever a lift, never
# below 0.6: the routine's nebula-to-sky ratio is the published pictures'
# ratio, they simply sit higher on the scale, median 0.23 against 0.16),
# and the chroma
# boost held at TONE_SATURATION instead of the morning render's 2.5. Applied
# on the composed, stretched image (apply_tone), after the luminance step
# and before any star recolouring: the stars are neutral under the gain and
# a neutral pixel has no hue, so they only take the pedestal. The gain's
# noise knee goes with it (PALETTE_GAIN_KNEE_SIGMA above; tone_knee()), or
# the O-III sky the gain scaled is what the pedestal lifts. Palettes only,
# like the gain. tone=None (the default) changes nothing anywhere.
TONE = None
TONE_HUBBLE = {"scnr": 1.0, "sky": 0.12, "mid": 0.2, "saturation": 1.3, "knee_sigma": 4.0}
TONE_HUE_CENTER = 100.0      # deg: the yellow-green an SCNR'd Ha+S-II mix lands on
TONE_HUE_WIDTH = 60.0        # deg: 40..160 move, red (0) and blue (240) do not
TONE_HUE_TARGET = 40.0       # deg: gold
TONE_HUE_PULL = 0.7
TONE_SKY_PCT = 20.0          # the field's luminance percentile that is "the sky"


def nebula_level(plane: np.ndarray, pct: float = PALETTE_LEVEL_PCT,
                 block: int = PALETTE_LEVEL_BLOCK) -> float:
    """A bright-nebula level of a subtracted plane that the stars cannot set:
    *pct* of the medians of block x block squares."""
    a = np.asarray(plane, dtype=np.float32)
    h, w = a.shape[0] // block * block, a.shape[1] // block * block
    if h == 0 or w == 0:
        return float(np.nanpercentile(a, pct))
    blocks = a[:h, :w].reshape(h // block, block, w // block, block)
    med = np.nanmedian(blocks, axis=(1, 3))
    return float(np.nanpercentile(med, pct))
_FILTER_NAMES = {"ha": "Ha", "h-alpha": "Ha", "o-iii": "O-III", "oiii": "O-III",
                 "o3": "O-III", "s-ii": "S-II", "sii": "S-II", "s2": "S-II"}


def parse_palette_gain(spec) -> Optional[object]:
    """`gain=` as typed -> None, "hubble" or {filter: factor}.

    Filters by their FITS names, case-insensitive (ha, o-iii/oiii/o3,
    s-ii/sii/s2); pairs separated by `/`. A dict or "hubble" passes through.
    """
    if spec is None or spec == "" or spec is False:
        return None
    if isinstance(spec, dict):
        return {_FILTER_NAMES.get(str(k).lower(), k): float(v) for k, v in spec.items()}
    text = str(spec).strip()
    if text.lower() in ("hubble", "classic"):
        return "hubble"
    out: dict[str, float] = {}
    for part in text.split("/"):
        part = part.strip()
        if not part:
            continue
        key, sep, val = part.partition(":")
        if not sep:
            key, sep, val = part.partition("=")
        name = _FILTER_NAMES.get(key.strip().lower())
        if name is None or not sep:
            raise ValueError(f"gain: expected hubble or Ha:0.4/O-III:1.5, got {spec!r}")
        try:
            f = float(val)
        except ValueError:
            raise ValueError(f"gain: {part!r} is not filter:number") from None
        if not f > 0:
            raise ValueError(f"gain: {name} must be > 0, got {f:g}")
        out[name] = f
    return out or None


def palette_gain_roles(recipe: str, gain) -> Optional[object]:
    """The parsed gain keyed by the recipe's ROLES (R/G/B), for _prepare.

    HOO points G and B at one filter, so a gain on O-III scales both. A
    recipe with a luminance (LRGB/HALRGB) refuses: it is colour, not a palette.
    """
    gain = parse_palette_gain(gain)
    if gain is None:
        return None
    mapping = RECIPES.get(str(recipe).upper())
    if mapping is None:
        raise ValueError(f"gain: unknown recipe {recipe!r}")
    if "L" in mapping:
        raise ValueError(f"gain: {recipe} is colour, not a palette; gain= is for HOO/SHO/HSO")
    if gain == "hubble":
        return "hubble"
    roles: dict[str, float] = {}
    for filt, f in gain.items():
        hit = [role for role in ("R", "G", "B") if mapping.get(role) == filt]
        if not hit:
            raise ValueError(f"gain: {recipe} has no {filt} channel")
        for role in hit:
            roles[role] = f
    return roles


def _block_median(a: np.ndarray, block: int) -> np.ndarray:
    h, w = a.shape
    ph, pw = (-h) % block, (-w) % block
    if ph or pw:
        a = np.pad(a, ((0, ph), (0, pw)), mode="edge")
    with np.errstate(all="ignore"):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)       # all-NaN blocks
            return np.nanmedian(a.reshape(a.shape[0] // block, block, a.shape[1] // block, block),
                                axis=(1, 3)).astype(np.float32)


def smooth_fill(plane: np.ndarray, block: int = PALETTE_FILL_BLOCK,
                mask: Optional[np.ndarray] = None) -> np.ndarray:
    """The plane without its stars: block medians, bilinearly back to size.

    A block median is blind to a star smaller than the block; what it keeps
    is the nebula and the sky at block resolution. With *mask* (0..1, the
    stars) the masked pixels are left out of the medians, because a bright
    star's halo fills a 16 px block and pulled the fill under it up (IC 410:
    the Ha profile went 5 ADU NEGATIVE against the fill at 20 px). A block
    the mask covers entirely is interpolated from its unmasked neighbours
    by normalised Gaussian smoothing at block resolution, narrow first
    (half a block) and wider only where nothing narrower reaches: a 4x
    block median pasted in instead carried the halo it was meant to
    exclude and showed as a red square around every bright star.
    """
    from scipy.ndimage import zoom, gaussian_filter
    a = np.asarray(plane, dtype=np.float32)
    h, w = a.shape
    if mask is not None:
        a = np.where(np.asarray(mask) > 0.5, np.nan, a).astype(np.float32)
    med = _block_median(a, block)
    good = np.isfinite(med)
    if not good.all():
        filled = np.where(good, med, 0.0).astype(np.float32)
        wgt = good.astype(np.float32)
        out = med.copy()
        need = ~good
        for sigma in (0.5, 1.0, 2.0, 4.0, 8.0):
            if not need.any():
                break
            num = gaussian_filter(filled, sigma, mode="nearest")
            den = gaussian_filter(wgt, sigma, mode="nearest")
            ok = need & (den > 0.05)
            out[ok] = num[ok] / den[ok]
            need &= ~ok
        if need.any():
            rest = float(np.nanmedian(a)) if np.isfinite(a).any() else 0.0
            out[need] = np.float32(rest)
        med = out
    up = zoom(med, block, order=1, mode="nearest", grid_mode=True)
    return np.ascontiguousarray(up[:h, :w])


def apply_palette_gain(subbed: dict[str, np.ndarray], gain,
                       level_pct: float = PALETTE_LEVEL_PCT,
                       protect_stars: bool = PALETTE_PROTECT_STARS,
                       star_discs=None, info: Optional[dict] = None,
                       star_mode: str = PALETTE_STAR_MODE, quiet=None, star_arms=None,
                       smooth_px: float = PALETTE_GAIN_SMOOTH_PX,
                       knee=PALETTE_GAIN_KNEE_SIGMA
                       ) -> tuple[dict[str, np.ndarray], Optional[dict[str, float]]]:
    """Scale the palette planes; returns (channels, {role: factor} used).

    Only the plane's smooth part is scaled (*smooth_px*, PALETTE_GAIN_SMOOTH_PX):
    the residual at smaller scales, which is the noise and whatever stars the
    mask missed, keeps its native amplitude, so a gained channel's sky is no
    noisier than the others'. 0 scales the whole plane. *knee* (sigmas,
    PALETTE_GAIN_KNEE_SIGMA; or {role: t ADU} pinned from a previous call's
    *info*["palette_knee"]) weights the smooth part's gain by
    s^2 / (s^2 + t^2) so the smooth sky's own scatter is not scaled either;
    0 or None scales all of it.

    *gain* is {role: factor} (applied as given, which is how a series pins
    one measurement) or "hubble" (measured here: each of R/G/B scaled so its
    nebula_level matches the highest). None leaves everything alone.

    With *protect_stars* a plane is P*g + M*(S - (P - F)*g): outside the
    star mask M the plane is simply scaled; inside, the smooth fill F under
    the star takes the gain and the star light S goes back on top. S is the
    star's own light above the fill (P - F) with star_mode "imaged", or
    with "neutral" (PALETTE_STAR_MODE) that light averaged over the
    distinct planes, the same in every channel, so the star is white at the
    palette's brightness; "none" is protect_stars=False. One mask for every
    plane, found on their sum, so a star is treated the same in each.
    *star_discs* (x, y, r) pins the stars a previous call found (returned
    in *info*["star_discs"]) instead of finding them again; see
    PALETTE_STAR_MAX_NPIX for why a series must. *quiet* is the same
    planes denoised, when the caller has them: the faint stars are found
    there and joined to the raw's (PALETTE_STAR_MATCH_PX). The bright stars'
    diffraction spikes get arms (spike_axis / spike_arms, returned in
    *info*["star_arms"]); *star_arms* pins a previous call's with *star_discs*.
    """
    if star_mode == "none":
        protect_stars = False
    if gain is None:
        return subbed, None
    roles = [c for c in ("R", "G", "B") if c in subbed]
    if gain == "hubble":
        levels = {c: nebula_level(subbed[c], level_pct) for c in roles}
        top = max(levels.values(), default=0.0)
        factors = {}
        for c, lv in levels.items():
            f = top / lv if lv > 0 and top > 0 else 1.0
            if f > PALETTE_GAIN_MAX:
                _logger.warning("Palette gain: %s level %.3g is noise against %.3g; "
                                "capped at x%g", c, lv, top, PALETTE_GAIN_MAX)
                f = PALETTE_GAIN_MAX
            factors[c] = f
    else:
        factors = {c: float(f) for c, f in dict(gain).items() if c in roles}
    out = dict(subbed)
    scaled = [c for c, f in factors.items() if f != 1.0]
    mask = None
    if scaled and protect_stars:
        touched = roles if star_mode == "neutral" else scaled
        shape = np.asarray(subbed[roles[0]]).shape
        arms = list(star_arms or [])
        if star_discs is not None:
            discs = list(star_discs)
            mask = (mask_from_discs(shape, discs, arms=arms, feather_max=PALETTE_STAR_FEATHER_MAX_PX)
                    if discs else None)
        else:
            distinct = {id(subbed[c]): subbed[c] for c in roles}
            total = np.sum([np.nan_to_num(np.asarray(p, dtype=np.float32))
                            for p in distinct.values()], axis=0)
            mask, minfo = star_mask(total, thresh_sigma=PALETTE_STAR_THRESH_SIGMA,
                                    max_npix=PALETTE_STAR_MAX_NPIX,
                                    radius_a=PALETTE_STAR_RADIUS_A,
                                    max_radius=PALETTE_STAR_MAX_RADIUS_PX,
                                    min_peak_flux=PALETTE_STAR_MIN_PEAK_FLUX,
                                    radius_from="peak")
            discs = minfo.get("discs", [])
            n_raw = len(discs)
            if quiet is not None and discs and "rms" in minfo:
                discs = join_quiet_stars(discs, quiet, roles, minfo["rms"])
            if discs:
                # the spikes' axis is read off the quiet planes when there are any
                axis_src = total
                if quiet is not None:
                    qd = {id(quiet[c]): quiet[c] for c in roles if c in quiet}
                    if qd:
                        axis_src = np.sum([np.nan_to_num(np.asarray(p, dtype=np.float32))
                                           for p in qd.values()], axis=0)
                axis = spike_axis(axis_src, discs)
                arms = spike_arms(discs, axis)
                mask = mask_from_discs(shape, discs, arms=arms, feather_max=PALETTE_STAR_FEATHER_MAX_PX)
                _logger.info("Palette gain: spikes %s", f"on {len(arms)} stars, axis {axis:.0f} deg"
                             if arms else "none found")
            _logger.info("Palette gain: %d stars %s (%d on the raw planes; %.2f%% of the field)",
                         len(discs), "made neutral" if star_mode == "neutral" else "kept as imaged",
                         n_raw, 100.0 * float(mask.mean()))
            if not discs:
                mask = None
        if info is not None:
            info["star_discs"] = discs
            info["star_arms"] = arms
    fills: dict[int, np.ndarray] = {}
    def fill_of(c):
        k = id(subbed[c])
        if k not in fills:
            fills[k] = smooth_fill(np.asarray(subbed[c], dtype=np.float32), mask=mask)
        return fills[k]
    star_common = None
    if mask is not None and star_mode == "neutral":
        # The star light above the fill, averaged over the distinct planes.
        planes = {id(subbed[c]): c for c in roles}
        star_common = np.mean([np.asarray(subbed[c], dtype=np.float32) - fill_of(c)
                               for c in planes.values()], axis=0).astype(np.float32)
    knee_adu: dict[str, float] = {}
    pinned_knee = dict(knee) if isinstance(knee, dict) else None
    knee_sig = 0.0 if isinstance(knee, dict) or knee is None else float(knee)
    done: dict[tuple, np.ndarray] = {}          # HOO: G and B are one plane, scale it once
    for c in (touched if mask is not None else scaled):
        f = factors.get(c, 1.0)
        key = (id(subbed[c]), f)
        if key in done:
            out[c] = done[key]
            continue
        p = np.asarray(subbed[c], dtype=np.float32)
        t = None
        if f != 1.0 and smooth_px and smooth_px > 0:
            fine = fine_residual(p, smooth_px)
            smooth = p - fine
            want_knee = (pinned_knee is not None and c in pinned_knee) or knee_sig > 0
            if want_knee:
                # the local level at the sky-structure scale, the discs left out
                m = knee_level(p, mask, PALETTE_GAIN_KNEE_PX)
            if pinned_knee is not None and c in pinned_knee:
                t = float(pinned_knee[c])
            elif knee_sig > 0:
                # the sky's scatter from the LOWER side of the distribution:
                # a nebula only adds, so below the median is sky (a field the
                # nebula half fills would double a two-sided MAD)
                sky = m if mask is None else m[np.asarray(mask) < 0.5]
                sky = sky[np.isfinite(sky)]
                if sky.size:
                    med = float(np.median(sky))
                    sig = med - float(np.percentile(sky, 15.87))
                else:
                    sig = 0.0
                t = knee_sig * sig
            if t is not None and t > 0:
                # the smooth part takes the factor weighted by m^2/(m^2+t^2)
                # on the local level m: the sky's own structure (within t)
                # keeps its amplitude, the nebula (many t up) the whole gain
                w = m * m / (m * m + np.float32(t * t))
                res = p + smooth * w * np.float32(f - 1.0)
                _logger.info("Palette gain: %s knee %.3g ADU (%g px sky scatter x %.1f)",
                             c, t, PALETTE_GAIN_KNEE_PX, knee_sig if knee_sig > 0 else float("nan"))
            else:
                # the residual took (f - 1) too much: give it back
                res = p * np.float32(f) - fine * np.float32(f - 1.0)
        else:
            res = p * np.float32(f)
        if mask is not None:
            # inside a disc: the fill under the star gained (the same knee, the
            # fill is smooth) and the star's light put back on top
            fill = fill_of(c)
            star = star_common if star_common is not None else (p - fill)
            if t is not None and t > 0:
                wf = m * m / (m * m + np.float32(t * t))
                fill_g = fill + fill * wf * np.float32(f - 1.0)
            else:
                fill_g = fill * np.float32(f)
            res = res * (1.0 - mask) + mask * (fill_g + star)
        if t is not None:
            knee_adu[c] = float(t)
        done[key] = res
        out[c] = res
    if info is not None:
        info["palette_knee"] = knee_adu or None
    return out, factors


PALETTE_STAR_SOURCE = "discs"       # "learned": the star layer from nn/starsplit, no discs (2026-11-21)
STAR_WEIGHT_FULL = 0.15             # a star layer this bright (stretched) switches the learned lighting off


def palette_gain_split(subbed: dict, starless: dict, gain, info: Optional[dict] = None,
                       knee=PALETTE_GAIN_KNEE_SIGMA, smooth_px: float = PALETTE_GAIN_SMOOTH_PX
                       ) -> tuple[dict, Optional[dict], Optional[np.ndarray]]:
    """The palette gain with the stars taken off first (2026-11-21).

    *starless* is {role: plane} from the learned split (nn/starsplit), on the
    same subtraction as *subbed*. The gain goes to the starless planes alone
    (apply_palette_gain with no discs, the smooth-part and knee rules as
    before) and the star layer, subbed - starless averaged over the distinct
    planes so a star is the same in every channel (the "neutral" rule), goes
    back on top. No disc is sized, no fill is painted: on IC 405's first
    gain-26 SHO the discs were the white cores of AE Aur and its neighbour
    while their halos and spikes ran 300 px, every pixel outside the disc
    took S-II x5.4 and O-III x6 and clipped magenta, and the block fill
    under one disc went wrong beside a saturated neighbour. Returns
    (channels, {role: factor}, star layer); (subbed, None, None) with no gain.
    """
    roles = [c for c in ("R", "G", "B") if c in subbed and c in starless]
    if gain is None or not roles:
        return subbed, None, None
    gained, factors = apply_palette_gain({c: starless[c] for c in roles}, gain,
                                         protect_stars=False, info=info, knee=knee, smooth_px=smooth_px)
    if not factors:
        return subbed, None, None
    distinct = {id(subbed[c]): c for c in roles}
    star = np.mean([np.nan_to_num(np.asarray(subbed[c], dtype=np.float32)
                                  - np.asarray(starless[c], dtype=np.float32))
                    for c in distinct.values()], axis=0).astype(np.float32)
    out = dict(subbed)
    done: dict[int, np.ndarray] = {}
    for c in roles:
        k = id(subbed[c])
        if k not in done:
            done[k] = (np.asarray(gained[c], dtype=np.float32) + star).astype(np.float32)
        out[c] = done[k]
    if info is not None:
        info["star_source"] = "learned"
        info["star_discs"] = None
        info["star_arms"] = None
    _logger.info("Palette gain: stars from the learned split put back neutral (%d planes)", len(distinct))
    return out, factors, star


def star_weight(star_layer: np.ndarray, white: float, soft: float,
                full: float = STAR_WEIGHT_FULL) -> np.ndarray:
    """0..1 per pixel: how much of the picture there is star light, from the
    star layer on the composite's own stretch; 1 where the layer's stretched
    value reaches *full*. The learned lighting ratio is weighted by 1 - w
    (synthetic_gain(star_weight=)), because the deconvolved synthetic L pulls
    a star's wing into its core and the ratio dipped below 1 in a ring round
    every medium star (IC 405, 2026-11-21: dark halos)."""
    y = np.clip(np.nan_to_num(star_layer) / max(float(white), 1e-6), 0.0, 1.0)
    st = np.arcsinh(y / soft) / np.arcsinh(1.0 / soft)
    return np.clip(st / max(float(full), 1e-6), 0.0, 1.0).astype(np.float32)


def knee_level(plane: np.ndarray, mask, sigma_px: float = PALETTE_GAIN_KNEE_PX) -> np.ndarray:
    """The plane's local level at *sigma_px* (gaussian), the star discs in
    *mask* (0..1, or None) left out by normalised convolution: what the gain's
    knee weighs a pixel's gain by (PALETTE_GAIN_KNEE_PX)."""
    from scipy.ndimage import gaussian_filter
    p = np.nan_to_num(np.asarray(plane, dtype=np.float32))
    if mask is None:
        return gaussian_filter(p, float(sigma_px), mode="nearest")
    wgt = (1.0 - np.clip(np.asarray(mask, dtype=np.float32), 0.0, 1.0))
    num = gaussian_filter(p * wgt, float(sigma_px), mode="nearest")
    den = gaussian_filter(wgt, float(sigma_px), mode="nearest")
    return num / np.maximum(den, 1e-3)


def fine_residual(plane: np.ndarray, sigma_px: float) -> np.ndarray:
    """*plane* minus its gaussian blur at *sigma_px*: the part the palette
    gain leaves at native amplitude (PALETTE_GAIN_SMOOTH_PX)."""
    from scipy.ndimage import gaussian_filter
    p = np.nan_to_num(np.asarray(plane, dtype=np.float32))
    return p - gaussian_filter(p, float(sigma_px), mode="nearest")


def flatten_local(plane: np.ndarray, mesh_px: int = PALETTE_QUIET_BKG_PX) -> np.ndarray:
    """*plane* minus a sigma-clipped local background on a *mesh_px* mesh
    (sep), so a point on bright nebula stands above its own surroundings."""
    import sep
    a = np.ascontiguousarray(np.nan_to_num(plane), dtype=np.float32)
    h, w = a.shape
    sep.set_extract_pixstack(max(300_000, h * w // 20))
    bkg = sep.Background(a, bw=int(mesh_px), bh=int(mesh_px), fw=1, fh=1)
    return a - bkg.back()


def join_quiet_stars(discs: list, quiet: dict, roles, raw_rms: float) -> list:
    """*discs* (x, y, r) found on the raw planes plus the stars found on the
    *quiet* (denoised) planes' sum that are not already among them: the
    quiet pass sees the faint stars (PALETTE_STAR_MATCH_PX comment), and
    its discs are sized from the raw's detection floor, not its own. The
    sum is flattened on a PALETTE_QUIET_BKG_PX local background first, or
    the nebula, far above the denoised noise, is one object that swallows
    every faint star on it."""
    distinct = {id(quiet[c]): quiet[c] for c in roles if c in quiet}
    if not distinct:
        return list(discs)
    total = np.sum([np.nan_to_num(np.asarray(p, dtype=np.float32))
                    for p in distinct.values()], axis=0)
    from scipy.spatial import cKDTree
    out = list(discs)
    counts = []
    for img in (total, flatten_local(total)):
        _, qinfo = star_mask(img, thresh_sigma=PALETTE_STAR_THRESH_SIGMA,
                             max_npix=PALETTE_STAR_MAX_NPIX, radius_a=PALETTE_STAR_RADIUS_A,
                             max_radius=PALETTE_STAR_MAX_RADIUS_PX,
                             min_peak_flux=PALETTE_STAR_MIN_PEAK_FLUX, radius_from="peak",
                             peak_floor=PALETTE_STAR_THRESH_SIGMA * raw_rms)
        extra = qinfo.get("discs", [])
        if not extra:
            if qinfo.get("why"):
                _logger.warning("Palette gain: faint stars not found on the denoised planes: %s",
                                qinfo["why"])
            counts.append(0)
            continue
        if out:
            have = cKDTree(np.array([(x, y) for x, y, _ in out]))
            d, _ = have.query(np.array([(x, y) for x, y, _ in extra]),
                              distance_upper_bound=PALETTE_STAR_MATCH_PX)
            new = [disc for disc, dist in zip(extra, d) if not np.isfinite(dist)]
        else:
            new = list(extra)
        out += new
        counts.append(len(new))
    _logger.info("Palette gain: %d faint stars from the denoised planes joined to %d "
                 "(%d on the sum, %d more on it flattened)", len(out) - len(discs), len(discs),
                 counts[0] if counts else 0, counts[1] if len(counts) > 1 else 0)
    return out


def describe_palette_gain(gain) -> str:
    if gain is None:
        return ""
    if isinstance(gain, str):
        return gain
    return "/".join(f"{k}:{float(v):g}" for k, v in gain.items())
# The difference map Ha - ratio*R is noise almost everywhere, and clipping it
# at zero keeps the positive half of that noise: measured on m33 channels
# with a 1 ADU Ha noise, the "excess" was non-zero on 49% of the field and
# put a pedestal plus speckle into R and L across the whole sky. The noise
# sigma is read from the NEGATIVE half of the map (pure noise: emission only
# adds on the positive side) and the excess starts this many sigma above it.
HA_NOISE_FLOOR_SIGMA = 2.0
# Planes _prepare derives rather than stacks. They have no sky: the excess
# map is zero-floored, so a sky/noise model fitted to it is meaningless and
# its "black point" is 0 by construction. The black-point pickers skip them.
DERIVED_PLANES = frozenset({"HA_EXCESS"})


# Below this stretched level of the reference luminance the synthetic boost
# is 1, ramping in to the full ratio by twice it. The ratio of two stretched
# frames near black is noise over noise: on IC 410 at full resolution the
# red specks (S-II blips the denoiser kept) sat at a reference of 0.006
# (median; 0.10 at the 90th percentile) and the deconvolution, which
# concentrates every small blob, lifted them up to x3, while across the
# field the boost at 0.1-0.4 was 1.00 (p90 1.02) and only above 0.4 (the
# stars: wing 0.79, core 1.21) did it do anything. 0.1 took the specks
# boosted past x1.2 from 4174 to 272 and changed no pixel above 0.3.
LEARNED_BOOST_FLOOR = 0.1


def synthetic_gain(lum: np.ndarray, ref: np.ndarray,
                   floor: float = LEARNED_BOOST_FLOOR, star_weight=None) -> np.ndarray:
    """The brightness factor a deconvolved synthetic luminance applies, from
    the stretched deconvolved frame and the stretched frame it was made from
    (stacking/deblur.SYNTHETIC_LUM / _REF, same black, same white, same
    curve). 1 where the reference is black (no information, nothing moved)
    and below *floor* (LEARNED_BOOST_FLOOR: noise over noise), ramping in to
    the ratio by 2 *floor*; capped at MAX_LUM_BOOST like the LRGB
    substitution. A set whose two frames are identical composes exactly as
    if neither were there."""
    with np.errstate(divide="ignore", invalid="ignore"):
        g = np.where(ref > 1e-4, lum / np.maximum(ref, 1e-4), 1.0)
    g = np.clip(np.nan_to_num(g, nan=1.0), 0.0, MAX_LUM_BOOST)
    if floor and floor > 0:
        conf = np.clip((np.nan_to_num(ref) - floor) / floor, 0.0, 1.0)
        g = 1.0 + (g - 1.0) * conf
    if star_weight is not None:
        # the stars are put back as imaged: the ratio never touches them
        g = 1.0 + (g - 1.0) * (1.0 - np.clip(np.asarray(star_weight, dtype=np.float32), 0.0, 1.0))
    return g.astype(np.float32)

# Per-channel inspection JPEGs are capped at the preview's size; full resolution
# is what the per-channel FITS is for.
CHANNEL_JPG_MAX_PX = 2200

# What `process <dso> <recipe> auto` sweeps. Chosen from the sh2-92 HOO study in
# Iris/sh2-92/analysis: white above 99.5 guts the nebula whatever else is set,
# and softening past 0.1 costs more than it returns, so the grid brackets the
# useful range rather than exploring past its edges. 27 variants renders in
# under a minute from cached channels.
AUTO_SWEEP: dict[str, list] = {
    "black_pct": [45.0, 55.0, 65.0],
    "white_pct": [99.0, 99.5, 99.9],
    "softening": [0.025, 0.05, 0.1],
}


def _squash(name: str) -> str:
    return "".join(ch for ch in str(name).upper() if ch.isalnum() or ch == "-")


def canonical_filter(name: str) -> Optional[str]:
    """Map any spelling of a filter onto the canonical key, or None.

    `resolve_filter` answers "which of these available names is my filter";
    this answers "what filter is this frame", which is what anything reading a
    FITS FILTER card actually needs. Matching that card literally is a silent
    data-loss bug whenever the capture software's spelling changes — see the
    `O2` entry in _ALIASES.
    """
    sq = _squash(name)
    for canon, spellings in _ALIASES.items():
        if sq == _squash(canon) or sq in {_squash(a) for a in spellings}:
            return canon
    return None


def resolve_filter(wanted: str, available: list[str]) -> Optional[str]:
    """Map a recipe's filter name onto whatever this DSO's frames actually say."""
    targets = {_squash(a) for a in _ALIASES.get(wanted, ())} | {_squash(wanted)}
    for name in available:
        if _squash(name) in targets:
            return name
    return None


def _stretch(chan: np.ndarray, black_pct: float, white: float,
             softening: float = SOFTENING,
             label: Optional[str] = None) -> np.ndarray:
    """asinh stretch onto 0..1 with a per-channel black and a SHARED white.

    black_pct is a percentile of this channel, so the same share of pixels goes
    to black on any target — see BLACK_PCT.

    With a *label*, logs the ADU the percentile actually resolved to. The
    percentile is a relative instruction and lands somewhere different on every
    channel and every target; the absolute value is the only way to see whether
    it crushed one channel's faint end while leaving another's intact. The white
    point is already reported in ADU for the same reason.
    """
    black = float(np.nanpercentile(chan, black_pct))
    if label:
        _logger.info("Stretch %s: black %.2f ADU (p%.1f), white %.2f, soft %.3f",
                     label, black, black_pct, white, softening)
    y = np.clip((chan - black) / max(white - black, 1e-6), 0.0, 1.0)
    return np.arcsinh(y / softening) / np.arcsinh(1.0 / softening)


PLANE_CELLS = 16          # sky-surface fit: cells across the short axis
# The sky surface may not go below the darkest sky in the frame (2026-12-20).
# On a field the nebula fills, the clipped quadratic fits the NEBULA: on IC 405
# Ha it peaked 12.5 ADU above the sky floor at the centre and dived to 4.4 ADU
# BELOW the floor in the one corner of real sky, so the subtraction took two
# thirds of the nebula and left that corner 4.7 ADU bright, a yellow glow as
# bright as what was left of the object. A surface whose lowest point sits
# more than SKY_SURFACE_MAX_DIVE pixel sigmas under the lowest cell median is
# describing something that is not sky (survey of 81 cached stacks: IC 405
# Ha 4.3, S-II 1.3, R 1.5, M33's four 1.2-4.7, Melotte 15 Ha 1.6; every other
# stack under 0.8), and the field gets the floor plane instead
# (sky_floor_plane): a tilted plane through its darkest cells, no curvature,
# no mesh, no edge roll-off, no residual mesh, because all four read the
# object as sky.
SKY_SURFACE_MAX_DIVE = 1.0
FLOOR_PLANE_START_PCT = 20.0      # the floor plane starts from the darkest fifth of the cells


def _cell_medians(chan: np.ndarray, cells: int = PLANE_CELLS):
    """(medians, x, y) of *cells* x (cells * aspect) cells; x, y are the cell
    centres as 0..1 of the frame."""
    h, w = chan.shape
    c = max(16, min(h, w) // max(1, cells))
    ny, nx = max(3, h // c), max(3, w // c)
    sub = np.asarray(chan[: ny * c, : nx * c], dtype=np.float32).reshape(ny, c, nx, c)
    med = np.nanmedian(np.nanmedian(sub, axis=3), axis=1)
    yy, xx = np.mgrid[:ny, :nx]
    return med, ((xx + 0.5) * c) / w, ((yy + 0.5) * c) / h


def _surface_terms(X, Y, quadratic: bool = True):
    t = [np.ones_like(X), X, Y] + ([X * X, X * Y, Y * Y] if quadratic else [])
    return np.stack(t, axis=-1)


def _evaluate_surface(coef: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    h, w = shape
    Y, X = np.mgrid[:h, :w]
    return (_surface_terms(X / w, Y / h, quadratic=len(coef) == 6) @ coef).astype(np.float32)


def _sky_plane_fit(chan: np.ndarray, cells: int = PLANE_CELLS):
    """(coef, cell medians, x, y) of the clipped quadratic sky_plane draws."""
    med, cx, cy = _cell_medians(chan, cells)
    keep = np.isfinite(med)
    coef = np.zeros(6)
    for _ in range(6):
        coef, *_ = np.linalg.lstsq(_surface_terms(cx[keep], cy[keep]), med[keep], rcond=None)
        res = med - _surface_terms(cx, cy) @ coef
        s = 1.4826 * np.nanmedian(np.abs(res[keep] - np.nanmedian(res[keep]))) + 1e-9
        new = np.isfinite(med) & (np.abs(res) < 2.5 * s)
        if new.sum() < 12 or np.array_equal(new, keep):
            break
        keep = new
    return coef, med, cx, cy


def sky_plane(chan: np.ndarray, cells: int = PLANE_CELLS) -> np.ndarray:
    """The smooth surface through the sky: a sigma-clipped least-squares
    quadratic (1, x, y, x^2, xy, y^2) through the medians of *cells* x
    (cells * aspect) cells. Galaxies, nebulae and bright stars are outliers
    to the fit and are clipped out of it; a sky slope (moonlight, haze, a
    light dome towards one horizon) and the residual vignetting dome are
    what it carries, out to the frame's edges. Returned at full size."""
    coef, _, _, _ = _sky_plane_fit(chan, cells)
    return _evaluate_surface(coef, chan.shape)


def pixel_noise(chan: np.ndarray) -> float:
    """The pixel noise from neighbour differences: structure-free, so a
    nebula under it does not count."""
    d = chan[:, 1:] - chan[:, :-1]
    return 1.4826 * float(np.nanmedian(np.abs(d - np.nanmedian(d)))) / np.sqrt(2.0) + 1e-6


def surface_dive(coef: np.ndarray, med: np.ndarray, noise: float) -> float:
    """How far the fitted sky surface goes under the darkest cell of the
    frame, in pixel sigmas (SKY_SURFACE_MAX_DIVE). The surface is read at the
    four corners and the cell centres: a quadratic's extreme over a rectangle
    is at a corner or inside."""
    ny, nx = med.shape
    yy, xx = np.mgrid[:ny, :nx]
    X = np.concatenate([((xx + 0.5) / nx).ravel(), [0.0, 1.0, 0.0, 1.0]])
    Y = np.concatenate([((yy + 0.5) / ny).ravel(), [0.0, 0.0, 1.0, 1.0]])
    low = float(np.min(_surface_terms(X, Y, quadratic=len(coef) == 6) @ coef))
    return (float(np.nanmin(med)) - low) / max(noise, 1e-6)


def sky_floor_plane(chan: np.ndarray, cells: int = PLANE_CELLS,
                    noise: Optional[float] = None) -> tuple[np.ndarray, dict]:
    """The sky under a field the object fills: a tilted plane (no curvature)
    through the darkest cells. Starts from the darkest FLOOR_PLANE_START_PCT
    of the cell medians and keeps, at every pass, the cells at or under the
    plane plus one scatter above it, so light above the floor never pulls it
    up and the plane cannot bend down into a corner. Returns (plane, info)."""
    med, cx, cy = _cell_medians(chan, cells)
    ok = np.isfinite(med)
    noise = pixel_noise(chan) if noise is None else noise
    h, w = chan.shape
    c = max(16, min(h, w) // max(1, cells))
    cell_noise = 3.0 * 1.2533 * noise / c            # three sigmas of a c x c median
    keep = ok & (med <= np.nanpercentile(med[ok], FLOOR_PLANE_START_PCT))
    coef = np.array([float(np.nanmin(med[ok])), 0.0, 0.0])
    for _ in range(10):
        if keep.sum() < 6:
            break
        coef, *_ = np.linalg.lstsq(_surface_terms(cx[keep], cy[keep], False), med[keep], rcond=None)
        res = med - _surface_terms(cx, cy, False) @ coef
        s = max(1.4826 * float(np.median(np.abs(res[keep]))), cell_noise)
        new = ok & (res < s)
        if np.array_equal(new, keep):
            break
        keep = new
    plane = _evaluate_surface(coef, chan.shape)
    corners = _surface_terms(np.array([0.0, 1.0, 0.0, 1.0]), np.array([0.0, 0.0, 1.0, 1.0]), False) @ coef
    return plane, {"cells": int(keep.sum()), "of": int(ok.sum()),
                   "tilt_adu": round(float(corners.max() - corners.min()), 3)}


EDGE_BAND = 0.10          # edge roll-off: the outer tenth of each axis is corrected
EDGE_SMOOTH = 50          # ...with the column/row medians smoothed to 1/50 of the axis


def _edge_rolloff(resid: np.ndarray, band: float = EDGE_BAND, smooth: int = EDGE_SMOOTH) -> np.ndarray:
    """Take the sky's residual roll-off out of the outer *band* of each axis.

    The master flat falls 1.5-3 % in the outer few hundred pixels of a side,
    and the sky in a light does not always fall with it (stray light does
    not pass through the same vignetting), so after the flat division the
    sky at that edge rises by the difference -- on ngc2276 (2026-10-22) +5 ADU,
    a sigma on a 16-frame stack, in the last 2 % of the width, a feature too
    sharp for the sky surface and too close to the edge for the mesh, whose
    model is held constant in its outer half-box. This takes the clipped
    median of every column (then every row), smooths it to 1/*smooth* of the
    axis, and subtracts it under a cosine window that is 1 at the edge and 0
    one *band* in. The interior is untouched: a nebula spanning the frame
    loses nothing inside the band, and a galaxy is clipped out of the medians.
    """
    out = np.asarray(resid, dtype=np.float32).copy()
    for axis in (0, 1):
        n = out.shape[1 - axis]
        med = np.nanmedian(out, axis=axis)
        dev = out - (med if axis == 0 else med[:, None])
        sig = 1.4826 * float(np.nanmedian(np.abs(dev))) + 1e-6
        med = np.nanmedian(np.where(np.abs(dev) < 3 * sig, out, np.nan), axis=axis)
        med = np.where(np.isfinite(med), med, 0.0).astype(np.float32)
        sm = gaussian_filter1d(med, max(2.0, n / smooth), mode="nearest")
        t = np.arange(n, dtype=np.float32)
        edge = np.minimum(t, n - 1 - t) / max(1.0, band * n)             # 0 at the edge, 1 one band in
        win = np.where(edge < 1, 0.5 + 0.5 * np.cos(np.pi * np.clip(edge, 0, 1)), 0.0).astype(np.float32)
        corr = sm * win
        out -= corr if axis == 0 else corr[:, None]
    return out


def fine_residual_background(resid: np.ndarray, box_px: int = FINE_MESH_PX,
                             max_object: float = FINE_MESH_MAX_OBJECT) -> tuple[Optional[np.ndarray], dict]:
    """The mid-scale sky left after the surface, the coarse mesh and the edge
    roll-off: a Background2D on *box_px* boxes with the extended light masked.

    *resid* is a background-subtracted plane (sky near 0). Returns (model,
    info): the model to subtract, zero-mean over the sky, or None when the
    stage does not apply, and a record of what it measured. The object mask
    grows out from the cores on the plane smoothed to FINE_MESH_SMOOTH_PX,
    in the tiers of FINE_MESH_TIERS; boxes more than half masked are interpolated from their neighbours, so the sky under a galaxy
    is what the sky around it says, not the halo. A mask over *max_object* of
    the field means the field is the object (a nebula) and the stage is
    skipped. Never raises: a failure is returned as a skipped stage.
    """
    info: dict = {"box_px": None, "object_fraction": None}
    try:
        from astropy.stats import SigmaClip
        from photutils.background import Background2D, SExtractorBackground
        from scipy.ndimage import binary_dilation, gaussian_filter

        a = np.asarray(resid, dtype=np.float32)
        h, w = a.shape
        k = 8
        hh, ww = h // k, w // k
        if hh < 8 or ww < 8:
            info["skipped"] = "frame too small"
            return None, info
        small = np.nanmean(a[: hh * k, : ww * k].reshape(hh, k, ww, k), axis=(1, 3))
        small = np.where(np.isfinite(small), small, np.nanmedian(small))
        # Stars go first: a median over FINE_MESH_STAR_PX takes out anything
        # smaller than a galaxy or a bright star's halo, so the cores found
        # below are the extended ones and a field of stars is not all skirt.
        from scipy.ndimage import median_filter
        sm = median_filter(small, size=max(3, int(round(FINE_MESH_STAR_PX / k))), mode="nearest")
        sm = gaussian_filter(sm, max(1.0, FINE_MESH_SMOOTH_PX / k))
        smed = float(np.median(sm))
        ssig = 1.4826 * float(np.median(np.abs(sm - smed))) + 1e-6
        # Is the sky the majority of this field? The pixel noise from a
        # high-pass (structure-free); when the smoothed plane's median sits
        # well above its own floor, most of the frame is above the sky -- a
        # nebula filling the field -- and the robust statistics below would
        # take the nebula for sky and the mesh would flatten it.
        d = a[:, 1:] - a[:, :-1]
        noise = 1.4826 * float(np.nanmedian(np.abs(d - np.nanmedian(d)))) / np.sqrt(2.0) + 1e-6
        above = smed - float(np.percentile(sm, 2))
        info["pixel_noise_adu"] = round(noise, 3)
        info["median_above_floor_adu"] = round(above, 3)
        if above > FINE_MESH_MAX_ABOVE_FLOOR * noise:
            info["skipped"] = "mostly object: the field's median sits %.1f ADU above its sky floor (%.1f sigma)" % (above, above / noise)
            return None, info
        # Objects are the cored things: a galaxy, a bright star, a halo around
        # either. The sky's own patches have no core. So the mask grows out
        # from cores in tiers, the brighter the core the wider the skirt it is
        # allowed (FINE_MESH_TIERS: pixel sigmas above the sky -> grow px), and
        # a coreless patch at the sky's level is left for the mesh.
        obj = np.zeros(sm.shape, dtype=bool)
        for nsig, grow_px in FINE_MESH_TIERS:
            core = sm > smed + nsig * noise
            if core.any():
                obj |= binary_dilation(core, iterations=max(1, int(round(grow_px / k))))
        frac = float(obj.mean())
        info["object_fraction"] = round(frac, 3)
        if frac > max_object:
            info["skipped"] = "mostly object: extended light covers %.0f %% of the field" % (100 * frac)
            return None, info
        mask = np.zeros((h, w), dtype=bool)
        mask[: hh * k, : ww * k] = np.repeat(np.repeat(obj, k, axis=0), k, axis=1)
        box = max(64, min(int(box_px), min(h, w) // 6))
        info["box_px"] = box
        bkg = Background2D(a, box_size=box, filter_size=1, mask=mask, exclude_percentile=50,
                           sigma_clip=SigmaClip(sigma=3.0), bkg_estimator=SExtractorBackground())
        model = bkg.background.astype(np.float32)
        model -= float(np.median(model[~mask])) if (~mask).any() else float(np.median(model))
        sky = model[~mask] if (~mask).any() else model
        info["amplitude_adu"] = round(float(np.percentile(sky, 95) - np.percentile(sky, 5)), 3)
        return model, info
    except Exception as exc:  # noqa: BLE001
        _logger.warning("fine residual background skipped: %s", exc, exc_info=True)
        info["skipped"] = "failed: %s" % exc
        return None, info


def _remove_gradient(chan: np.ndarray, mesh: int = BG_MESH_FRACTION, fine: bool = True,
                     info: Optional[dict] = None, name: Optional[str] = None,
                     object_floor: bool = True) -> np.ndarray:
    """Subtract a coarse 2-D background model — vignetting and sky gradient.

    The sky's smooth surface goes first (sky_plane: a clipped quadratic), the
    mesh model second, on what it leaves, and the edge roll-off last
    (_edge_rolloff: the flat's edge, which neither of the first two reach). The mesh alone cannot reach a slope at the frame's edges:
    its model is interpolated between the box centres and held constant in
    the outer half-box, so a 30 ADU left-to-right slope (ngc2276, a moonlit
    night, 2026-10-22) came out flat in the middle and still +/-5 ADU in the
    outer 800 px -- a sigma on a 16-frame stack, one edge clipped to black and
    the other a bright blue band under the stretch. The surface carries the
    slope and the dome to the edges; the mesh then has only the local sky to
    model, which it does as before.

    A field the object fills gets none of that (*object_floor*,
    SKY_SURFACE_MAX_DIVE): when the fitted surface goes under the darkest sky
    in the frame it has fitted the object, and the field gets the floor plane
    alone (sky_floor_plane). The stage is recorded in info["sky_surface"] and,
    as a skipped residual mesh, in info["fine_mesh"]. *object_floor* False is
    the rule before 2026-12-20, kept for the star split, whose network was
    trained on planes prepared that way and puts the background back.

    Falls back to a flat median subtraction if photutils is unavailable, which
    leaves the gradient in but never makes things worse.
    """
    coef, med, _, _ = _sky_plane_fit(chan)
    if object_floor:
        noise = pixel_noise(chan)
        dive = surface_dive(coef, med, noise)
        if dive > SKY_SURFACE_MAX_DIVE:
            plane, pinfo = sky_floor_plane(chan, noise=noise)
            why = ("mostly object: the sky surface dips %.1f sigma under the darkest sky; "
                   "floor plane through %d of %d cells, tilt %.2f ADU, nothing else removed"
                   % (dive, pinfo["cells"], pinfo["of"], pinfo["tilt_adu"]))
            _logger.info("Background %s: %s", name or "?", why)
            if info is not None:
                info.setdefault("sky_surface", {})[name or "?"] = {
                    "rule": "floor_plane", "dive_sigma": round(dive, 2), **pinfo}
                info.setdefault("fine_mesh", {})[name or "?"] = {
                    "box_px": None, "object_fraction": None, "skipped": why}
            return chan - plane
        if info is not None:
            info.setdefault("sky_surface", {})[name or "?"] = {
                "rule": "quadratic", "dive_sigma": round(dive, 2)}
    try:
        from astropy.stats import SigmaClip
        from photutils.background import Background2D, SExtractorBackground
        flat = chan - _evaluate_surface(coef, chan.shape)
        box = max(64, min(chan.shape) // max(1, mesh))
        bkg = Background2D(
            flat, box_size=box, filter_size=3,
            sigma_clip=SigmaClip(sigma=3.0), bkg_estimator=SExtractorBackground(),
        )
        resid = _edge_rolloff(flat - bkg.background)
    except Exception:
        _logger.warning("Background2D unavailable — leaving the gradient in",
                        exc_info=True)
        return chan - float(np.nanmedian(chan))
    if fine:
        # The residual mesh (FINE_MESH_PX): what the three stages above leave
        # at the 100-500 px scale, with the extended light masked out.
        model, finfo = fine_residual_background(resid, max_object=FINE_MESH_MAX_OBJECT)
        if model is not None:
            resid = resid - model
        if info is not None:
            info.setdefault("fine_mesh", {})[name or "?"] = finfo
    return resid


def ha_continuum_ratio(ha: np.ndarray, r: np.ndarray,
                       top_pct: float = HA_CONTINUUM_TOP_PCT,
                       min_pix: int = HA_CONTINUUM_MIN_PIX) -> Optional[float]:
    """Ha/R for continuum sources — the share of R an Ha frame also sees.

    Both inputs must be background-subtracted and on the same grid. Measured
    as the median Ha/R over the brightest R pixels (stars and galaxy body);
    HII regions push individual ratios up, but they are a minority of bright
    pixels and the median steps over them. Returns None when there is nothing
    bright enough to measure — the caller then blends the raw Ha, which is
    wrong in a visible way (red stars) rather than a silent one.
    """
    ok = np.isfinite(ha) & np.isfinite(r) & (r > 0)
    if not ok.any():
        return None
    pct = float(top_pct)
    while True:
        cut = float(np.nanpercentile(r[ok], pct))
        sel = ok & (r > cut)
        if int(sel.sum()) >= min_pix or pct <= 50.0:
            break
        pct -= 10.0
    if int(sel.sum()) < 10:
        return None
    ratio = float(np.nanmedian(ha[sel] / r[sel]))
    if not np.isfinite(ratio) or ratio <= 0:
        return None
    _logger.info("Ha continuum ratio %.4f from %d R pixels above p%.0f (%.2f ADU)",
                 ratio, int(sel.sum()), pct, cut)
    return ratio


def apply_ha_blend(subbed: dict[str, np.ndarray], gain: float = HA_GAIN,
                   ratio: Optional[float] = None
                   ) -> tuple[dict[str, np.ndarray], Optional[float]]:
    """Fold the Ha excess into R and L; returns (channels, ratio used).

    Expects background-subtracted channels with an "HA" plane. R and L are
    replaced by R + gain*excess and L + gain*excess; "HA" is left as the raw
    subtracted plane and "HA_EXCESS" is added, so the exporters can show what
    was blended. Without "HA" the channels come back untouched, and with gain
    0 only the excess map is added — HALRGB with ha=0 is exactly LRGB.
    *ratio* pins the continuum share (a movie measures it once on the full
    stack and reuses it for every depth, so the frames share one blend as
    they share one stretch); None measures it here.
    """
    if "HA" not in subbed or "R" not in subbed:
        return subbed, None
    out = dict(subbed)
    ha = out["HA"]
    if ratio is None:
        ratio = ha_continuum_ratio(ha, out["R"])
    if ratio is None:
        _logger.warning("Ha continuum ratio not measurable — blending the raw Ha "
                        "(stars will redden); check the Ha stack")
        diff = np.asarray(ha, dtype=np.float32)
    else:
        diff = (ha - ratio * out["R"]).astype(np.float32)
    # Noise floor from the negative half of the map, MAD-scaled to sigma.
    neg = diff[np.isfinite(diff) & (diff < 0)]
    sigma = float(1.4826 * np.median(-neg)) if neg.size else 0.0
    floor = HA_NOISE_FLOOR_SIGMA * sigma
    excess = np.clip(diff - floor, 0.0, None)
    out["HA_EXCESS"] = excess
    gain = float(gain)
    lit = float(np.mean(excess > 0)) * 100.0
    _logger.info("Ha excess: noise %.2f ADU, floor %.2f ADU, above it on %.1f%% "
                 "of pixels, p99.9 %.2f ADU", sigma, floor, lit,
                 float(np.nanpercentile(excess, 99.9)))
    if gain != 0.0:
        out["R"] = out["R"] + gain * excess
        if "L" in out:
            out["L"] = out["L"] + gain * excess
        _logger.info("Ha blend: gain %.2f -> R%s", gain, " and L" if "L" in out else "")
    return out, ratio


# --- colour planes matched in width -----------------------------------------
#
# A star's colour in an LRGB composite is the ratio of the colour planes pixel
# by pixel, and the planes do not share a PSF: each filter is focused and shot
# in its own hour, in its own seeing. On IC 405 (2026-11-18/19) the B frames
# ran 5.0 px half-width against 4.0 in R and G (N.I.N.A's HFR 7.9 against
# 7.3), so relative to green the blue light in a star's core was half what it
# was in the wings, and every star had a yellow core inside a cyan halo
# ("stars are an odd color and looks like a registration issue"; the
# registration was within 0.1 px). The fix is on the linear planes, before
# the balance and the stretch: the sharper colour planes are blurred with a
# Gaussian to the broadest one's width, measured on the field's own stars. L
# is never touched and L carries the detail, so the picture loses nothing a
# viewer sees; the colour simply stops changing with radius. Broadband
# recipes only, the caller says so (chroma_match): a palette's stars are
# made neutral by other means. Measured on the raw set, pinned on the rest.
CHROMA_MATCH_MIN_SIGMA = 0.3     # px: a smaller correction is the measurement's noise
CHROMA_MATCH_MAX_SIGMA = 4.0     # px: a larger one is a bad measurement; capped and said
CHROMA_MATCH_MAX_STARS = 400
CHROMA_MATCH_MIN_STARS = 20
CHROMA_MATCH_PEAK_SIGMA = 40.0   # a star is a peak this far above the reference's noise
_HALF_TO_SIGMA = 1.0 / float(np.sqrt(2.0 * np.log(2.0)))   # Gaussian half-max radius -> sigma


def star_half_widths(planes: dict[str, np.ndarray], ref_name: str,
                     max_stars: int = CHROMA_MATCH_MAX_STARS) -> tuple[dict, int]:
    """({plane: half-max radius, px}, stars): the mean star's half-max radius per plane.

    Stars are peaks on the reference plane (L when the caller has it, else G)
    CHROMA_MATCH_PEAK_SIGMA above its noise and below its brightest 0.005 %
    of pixels (saturated cores), the brightest *max_stars* of them, 14 px
    from any edge. Every plane is measured on the SAME stars at the SAME
    pixels (the planes share a grid): each star's 25 px cutout has its local
    sky (the 10-12 px annulus) taken off and is divided by its own centre,
    the cutouts are combined by the pixel-wise median, and the half-max
    radius is read off that mean star's radial profile by interpolation.
    """
    from scipy import ndimage
    ref = np.nan_to_num(np.asarray(planes[ref_name], dtype=np.float32))
    sample = ref[::8, ::8]
    med = float(np.median(sample))
    sig = 1.4826 * float(np.median(np.abs(sample - med))) or 1.0
    top = float(np.percentile(sample, 99.995))
    peaks = ndimage.maximum_filter(ref, size=31)
    ys, xs = np.nonzero((ref == peaks) & (ref > med + CHROMA_MATCH_PEAK_SIGMA * sig) & (ref < top))
    h, w = ref.shape
    keep = (ys >= 14) & (xs >= 14) & (ys < h - 14) & (xs < w - 14)
    ys, xs = ys[keep], xs[keep]
    order = np.argsort(ref[ys, xs])[::-1][:max_stars]
    ys, xs = ys[order], xs[order]
    if len(ys) == 0:
        return {}, 0
    yy, xx = np.mgrid[-12:13, -12:13]
    rr = np.hypot(yy, xx)
    ann = (rr >= 10) & (rr < 12)
    rings = [(rr >= i) & (rr < i + 1) for i in range(13)]
    widths = {}
    for name, plane in planes.items():
        a = np.nan_to_num(np.asarray(plane, dtype=np.float32))
        cuts = np.stack([a[y - 12:y + 13, x - 12:x + 13] for y, x in zip(ys, xs)])
        cuts = cuts - np.median(cuts[:, ann], axis=1)[:, None, None]
        centre = cuts[:, 12, 12]
        ok = centre > 0
        if int(ok.sum()) < CHROMA_MATCH_MIN_STARS:
            continue
        star = np.median(cuts[ok] / centre[ok][:, None, None], axis=0)
        prof = np.array([float(star[m].mean()) for m in rings])
        below = np.nonzero(prof < 0.5)[0]
        if len(below) == 0 or below[0] == 0:
            continue
        i = int(below[0])
        frac = (prof[i - 1] - 0.5) / max(prof[i - 1] - prof[i], 1e-9)
        widths[name] = float(i - 1 + frac + 0.5)      # ring i spans radii i..i+1: its centre is i + 0.5
    return widths, int(len(ys))


def match_colour_widths(subbed: dict[str, np.ndarray], sigmas: Optional[dict] = None,
                        info: Optional[dict] = None) -> dict[str, np.ndarray]:
    """R, G and B brought to one star width: the sharper planes blurred to the broadest.

    *sigmas* pins given per-plane Gaussian sigmas (the denoised and learned
    sets take the raw set's); otherwise they are measured here from
    star_half_widths and written to info["chroma_match"] as {widths, sigmas,
    stars, reference}. A plane needing less than CHROMA_MATCH_MIN_SIGMA is
    left as it is; more than CHROMA_MATCH_MAX_SIGMA is capped and recorded.
    Planes not blurred come back as the same arrays. L and HA are never touched.
    """
    from scipy import ndimage
    out = dict(subbed)
    if sigmas is None:
        if not all(c in subbed for c in ("R", "G", "B")):
            if info is not None:
                info["chroma_match"] = {"skipped": "needs R, G and B"}
            return out
        ref_name = "L" if "L" in subbed else "G"
        widths, n = star_half_widths({c: subbed[c] for c in ("R", "G", "B")} | {ref_name: subbed[ref_name]},
                                     ref_name)
        rgb = {c: widths[c] for c in ("R", "G", "B") if c in widths}
        if len(rgb) < 3:
            if info is not None:
                info["chroma_match"] = {"skipped": "only %d stars measured (need %d)" % (n, CHROMA_MATCH_MIN_STARS),
                                        "stars": n, "widths": widths}
            _logger.warning("Colour width match: left alone -- %s", info["chroma_match"]["skipped"] if info else "")
            return out
        broadest = max(rgb.values())
        sigmas = {}
        capped = []
        for c, hw in rgb.items():
            extra = float(np.sqrt(max((broadest * _HALF_TO_SIGMA) ** 2 - (hw * _HALF_TO_SIGMA) ** 2, 0.0)))
            if extra < CHROMA_MATCH_MIN_SIGMA:
                extra = 0.0
            elif extra > CHROMA_MATCH_MAX_SIGMA:
                capped.append(c)
                extra = CHROMA_MATCH_MAX_SIGMA
            sigmas[c] = round(extra, 3)
        if info is not None:
            info["chroma_match"] = {"widths": {c: round(v, 2) for c, v in widths.items()},
                                    "sigmas": dict(sigmas), "stars": n, "reference": ref_name,
                                    **({"capped": capped} if capped else {})}
        _logger.info("Colour width match on %d stars (%s): half-max %s px; blur %s",
                     n, ref_name, " ".join(f"{c} {v:.2f}" for c, v in sorted(widths.items())),
                     " ".join(f"{c} sigma {v:.2f}" for c, v in sorted(sigmas.items()) if v) or "none needed")
    for c, s in (sigmas or {}).items():
        if c not in out or not s or float(s) <= 0.0:
            continue
        a = out[c]
        nans = np.isnan(a)
        b = ndimage.gaussian_filter(np.nan_to_num(a).astype(np.float32), float(s), truncate=3.0)
        if nans.any():
            b[nans] = np.nan
        out[c] = b.astype(a.dtype, copy=False)
    return out


def star_white_balance(subbed: dict[str, np.ndarray],
                       max_stars: int = STAR_WB_MAX_STARS,
                       min_stars: int = STAR_WB_MIN_STARS) -> tuple[dict, dict]:
    """({R, G, B: factor}, info): the scaling that makes the median star neutral.

    Stars are found on L (or G) with sep, kept if compact, round, unsaturated
    and away from the edge, and the brightest *max_stars* are measured in R, G
    and B through one aperture with a local annulus. The factors are the
    inverse of the median R/G and B/G. Fewer than *min_stars* usable stars
    means no change at all -- an identity with a reason -- never a guess.
    """
    identity = {"R": 1.0, "G": 1.0, "B": 1.0}
    if not all(c in subbed for c in ("R", "G", "B")):
        return identity, {"why": "needs R, G and B"}
    try:
        import sep
    except ImportError:
        return identity, {"why": "sep not installed"}
    ref_name = "L" if "L" in subbed else "G"
    ref = np.ascontiguousarray(np.nan_to_num(subbed[ref_name]), dtype=np.float32)
    try:
        bkg = sep.Background(ref)
        data = ref - bkg.back()
        rms = float(bkg.globalrms) or 1.0
        objs = sep.extract(data, STAR_WB_THRESH_SIGMA, err=rms, minarea=7)
    except Exception as exc:  # noqa: BLE001
        return identity, {"why": "star detection failed: %s" % exc}
    h, w = ref.shape
    e = STAR_WB_EDGE_PX
    keep = ((objs["b"] / np.maximum(objs["a"], 1e-6)) > 0.6)
    keep &= (objs["npix"] >= 7) & (objs["npix"] <= STAR_WB_MAX_NPIX)
    keep &= (objs["x"] > e) & (objs["x"] < w - e) & (objs["y"] > e) & (objs["y"] < h - e)
    keep &= objs["peak"] < float(np.nanpercentile(ref, 99.995))     # saturated cores
    objs = objs[keep]
    if len(objs) < min_stars:
        return identity, {"why": "only %d usable stars (need %d)" % (len(objs), min_stars),
                          "stars": int(len(objs))}
    objs = objs[np.argsort(objs["flux"])[::-1][:max_stars]]
    # Aperture from the stars themselves, so this works at any binning.
    a_med = float(np.median(objs["a"]))
    r_ap = float(np.clip(4.0 * a_med, 4.0, 16.0))
    ann = (r_ap * 1.8, r_ap * 3.0)
    flux = {}
    for c in ("R", "G", "B"):
        plane = np.ascontiguousarray(np.nan_to_num(subbed[c]), dtype=np.float32)
        f, _err, _flag = sep.sum_circle(plane, objs["x"], objs["y"], r_ap, bkgann=ann, subpix=5)
        flux[c] = np.asarray(f, dtype=np.float64)
    good = (flux["G"] > 0) & (flux["R"] > 0) & (flux["B"] > 0)
    if int(good.sum()) < min_stars:
        return identity, {"why": "only %d stars with positive flux in all three channels"
                                 % int(good.sum()), "stars": int(good.sum())}
    rr = flux["R"][good] / flux["G"][good]
    bb = flux["B"][good] / flux["G"][good]
    med_r, med_b = float(np.median(rr)), float(np.median(bb))
    info = {"stars": int(good.sum()), "reference": ref_name,
            "aperture_px": round(r_ap, 1),
            "median_R_over_G": round(med_r, 4), "median_B_over_G": round(med_b, 4),
            "mad_R": round(float(np.median(np.abs(rr - med_r)) / med_r), 4),
            "mad_B": round(float(np.median(np.abs(bb - med_b)) / med_b), 4)}
    return {"R": 1.0 / med_r, "G": 1.0, "B": 1.0 / med_b}, info


def apply_white_balance(subbed: dict[str, np.ndarray], mode,
                        factors: Optional[dict] = None) -> tuple[dict, dict]:
    """Scale the colour channels; *factors* applies given ones instead of
    measuring. See _prepare for why a series must share one set."""
    if factors:
        out = dict(subbed)
        for c, f in factors.items():
            if c in out and f != 1.0:
                out[c] = out[c] * float(f)
        return out, {"mode": "given", "factors": dict(factors)}
    return _measure_white_balance(subbed, mode)


def _measure_white_balance(subbed: dict[str, np.ndarray], mode) -> tuple[dict, dict]:
    """(channels, info) with R and B scaled per *mode*; "none" returns the input."""
    if not mode or str(mode).lower() in ("none", "off", "0", "false"):
        return subbed, {"mode": "none", "factors": {"R": 1.0, "G": 1.0, "B": 1.0}}
    if str(mode).lower() != "stars":
        raise ValueError("wb must be 'none' or 'stars', not %r" % (mode,))
    factors, info = star_white_balance(subbed)
    out = dict(subbed)
    for c in ("R", "B"):
        if c in out and factors[c] != 1.0:
            out[c] = out[c] * np.float32(factors[c])
    if info.get("why"):
        _logger.warning("White balance: left alone -- %s", info["why"])
    else:
        _logger.info("White balance from %d stars on %s: R x%.3f  B x%.3f "
                     "(median R/G %.3f, B/G %.3f; scatter %.1f%% / %.1f%%)",
                     info["stars"], info["reference"], factors["R"], factors["B"],
                     info["median_R_over_G"], info["median_B_over_G"],
                     100 * info["mad_R"], 100 * info["mad_B"])
    return out, {"mode": "stars", "factors": factors, **info}


# --- RGB stars on a narrowband palette ---------------------------------------
#
# A narrowband palette gives every star the palette's colour: in HSO a G2
# star is whatever Ha:S-II:O-III its continuum happens to be, which is not a
# colour any star has. `stars=rgb` keeps the palette's brightness inside a
# star mask and takes the hue there from an RGB stack of the same field —
# the LRGB rule (luminance from one image, chroma from another) applied only
# where the mask is on. Outside the mask the palette is untouched, so the
# nebula never sees the RGB data.
#
# The mask is built from stars detected on the reference stack, kept only if
# compact and round (a nebula knot or a galaxy core fails the size cut and
# stays palette), each drawn as a flat disc a few times its own size with a
# Gaussian skirt so the hue change has no edge.
STAR_MASK_THRESH_SIGMA = 5.0
STAR_MASK_MIN_AXIS_RATIO = 0.5
STAR_MASK_MAX_NPIX = 2500       # bigger is a knot or a core, not a star
STAR_MASK_RADIUS_A = 3.0        # disc radius in units of sep's semi-major axis a
STAR_MASK_MIN_RADIUS_PX = 3.0
STAR_MASK_MAX_RADIUS_PX = 60.0
STAR_MASK_FEATHER = 0.6         # skirt sigma as a fraction of the disc radius
STAR_PEAK_R0 = 5.0              # radius_from="peak": px at the detection threshold ...
STAR_PEAK_R_PER_DEX = 12.0      # ... plus this per decade of peak above it ...
# ... plus a halo term for the bright ones: the halo grows faster than the
# log. Melotte 15 on the denoised sum (1 ADU isophote, sky and spikes out):
# 108 px at 4.2 dex above the floor, 84-116 at 4.0, 80 at 3.8, 70 at 3.5,
# 52-68 at 3.2; 5 + 12 d gives 56 at 4.2 and the halo outside the disc took
# the palette gain (magenta). 30 (d - 2.5)^2 beyond 2.5 dex: 146 at 4.2,
# 120 at 4.0, 101 at 3.8, 77 at 3.5, 58 at 3.2.
STAR_PEAK_HALO_FROM_DEX = 2.5
STAR_PEAK_HALO_PER_DEX2 = 30.0
# Diffraction spikes, same stars: four arms on two axes 90 deg apart, the
# axes' angle measured on the field (spike_axis: the spider's orientation
# on the sensor, 67 deg on Melotte 15, could change with a camera
# rotation), length 40 + 100 (d - 2.5)^2 px (Melotte 15 at 1 ADU: 200-400 px
# at 4.0-4.2 dex, 150-370 at 3.8, 90-180 at 3.4, 50-100 at 3.1), half-width
# 4 px plus a 3 px feather. Outside the mask a spike took the gain and was
# red ("difraction spike are red", 2026-10-28).
STAR_SPIKE_FROM_DEX = 2.5
STAR_SPIKE_L0 = 40.0
STAR_SPIKE_L_PER_DEX2 = 100.0
STAR_SPIKE_MAX_LEN_PX = 400.0
STAR_SPIKE_HALF_WIDTH_PX = 4.0
STAR_SPIKE_FEATHER_PX = 3.0
STAR_SPIKE_MIN_CONTRAST = 3.0   # folded azimuthal profile peak / median, or the field has no spikes
STAR_CHROMA_FLOOR = 0.04        # RGB luminance (0..1) below which the palette keeps its colour


def star_mask(chan: np.ndarray, thresh_sigma: float = STAR_MASK_THRESH_SIGMA,
              max_npix: int = STAR_MASK_MAX_NPIX,
              radius_a: float = STAR_MASK_RADIUS_A,
              max_radius: float = STAR_MASK_MAX_RADIUS_PX,
              feather: float = STAR_MASK_FEATHER,
              min_peak_flux: float = 0.0,
              radius_from: str = "isophote",
              peak_floor: Optional[float] = None,
              feather_max: Optional[float] = None) -> tuple[np.ndarray, dict]:
    """(mask 0..1, info) — feathered discs on the stars of *chan*.

    *chan* is a linear stack (background-subtracted or not; sep models the
    background itself). Sources are kept if round, not too large and not on
    the edge; the disc radius follows sep's isophotal size, so a bright star
    with a wide profile gets a wider disc than a faint one. *min_peak_flux*
    is a compactness cut, peak over isophotal flux: a star is a point, so
    its peak is a large share of its flux (IC 410 at 3 sigma: 0.011 for the
    brightest, halo included, 0.018 median), an HII knot or a nebula blob
    is not (0.0004-0.002). 0 turns it off. *radius_from* "peak" sizes the
    disc from the star's peak instead of its isophote: STAR_PEAK_R0 px at
    the detection threshold plus STAR_PEAK_R_PER_DEX per decade above it
    (IC 410: a 1756 ADU star's halo reaches 30-45 px, 5 + 12 * 2.5 = 35), so
    a star on bright nebula, whose isophote is the nebula's, gets the disc
    its brightness earns and not one the size of the knot it sits on.
    *peak_floor* (ADU) is the floor those radii are counted from when it is
    not this image's own threshold: a denoised plane's noise is a tenth of
    the raw's, so counted from its threshold every star is a decade
    brighter and the discs cover the field (Melotte 15: 40 %).
    """
    import sep
    a = np.ascontiguousarray(np.nan_to_num(chan), dtype=np.float32)
    h, w = a.shape
    mask = np.zeros((h, w), np.float32)
    # sep's default 300k-pixel stack fills on a quiet (denoised) 60 Mpx frame
    sep.set_extract_pixstack(max(300_000, h * w // 20))
    try:
        bkg = sep.Background(a)
        data = a - bkg.back()
        rms = float(bkg.globalrms) or 1.0
        objs = sep.extract(data, thresh_sigma, err=rms, minarea=5)
    except Exception as exc:  # noqa: BLE001
        return mask, {"stars": 0, "why": "star detection failed: %s" % exc}
    keep = (objs["b"] / np.maximum(objs["a"], 1e-6)) >= STAR_MASK_MIN_AXIS_RATIO
    keep &= objs["npix"] <= max_npix
    if min_peak_flux > 0:
        keep &= (objs["peak"] / np.maximum(objs["flux"], 1e-6)) >= min_peak_flux
    objs = objs[keep]
    if radius_from == "peak":
        floor = max(peak_floor if peak_floor is not None else thresh_sigma * rms, 1e-6)
        discs = [(float(o["x"]), float(o["y"]),
                  float(np.clip(radius_from_dex(np.log10(max(float(o["peak"]) / floor, 1.0))),
                                STAR_MASK_MIN_RADIUS_PX, max_radius)))
                 for o in objs]
    else:
        discs = [(float(o["x"]), float(o["y"]),
                  float(np.clip(radius_a * float(o["a"]), STAR_MASK_MIN_RADIUS_PX, max_radius)))
                 for o in objs]
    n = paint_discs(mask, discs, feather, feather_max)
    return mask, {"stars": n, "detected": int(len(keep)), "kept": int(keep.sum()),
                  "coverage": float(mask.mean()), "discs": discs, "rms": rms}


def radius_from_dex(d: float) -> float:
    """Disc radius (px, uncapped) of a star *d* decades above the detection
    floor: STAR_PEAK_R0 + STAR_PEAK_R_PER_DEX d, plus the halo term."""
    return (STAR_PEAK_R0 + STAR_PEAK_R_PER_DEX * d
            + STAR_PEAK_HALO_PER_DEX2 * max(d - STAR_PEAK_HALO_FROM_DEX, 0.0) ** 2)


def dex_from_radius(r: float) -> float:
    """radius_from_dex inverted (it is monotonic); a capped radius reads as
    the cap's dex, which is the brightest the formula knows."""
    d = (r - STAR_PEAK_R0) / STAR_PEAK_R_PER_DEX
    if d <= STAR_PEAK_HALO_FROM_DEX:
        return max(d, 0.0)
    lo, hi = STAR_PEAK_HALO_FROM_DEX, STAR_PEAK_HALO_FROM_DEX + 10.0
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if radius_from_dex(mid) < r:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def spike_axis(chan: np.ndarray, discs, n: int = 4) -> Optional[float]:
    """The diffraction spikes' axis angle (deg, 0..90, from +x towards +y on
    the stored grid) measured on the *n* biggest *discs* of *chan*: the
    azimuthal median profile of an annulus 0.5-1.5 r around each, folded modulo
    90 (four arms on two axes), summed over the stars. None when the folded
    profile's peak is under STAR_SPIKE_MIN_CONTRAST times its median: no
    spikes, or none the mask needs."""
    if not discs:
        return None
    big = sorted(discs, key=lambda t: -t[2])[:n]
    h, w = chan.shape
    prof = np.zeros(180, np.float64)
    for cx, cy, r in big:
        # inside the halo, where the spikes stand above it; outside the disc the
        # nebula wins (Melotte 15, 1.5-4 r: no axis; 0.5-1.5 r: 67 deg, clear)
        r_in, r_out = 0.5 * r, max(1.5 * r, 0.5 * r + 40.0)
        R = int(np.ceil(r_out))
        x0, x1 = max(0, int(cx) - R), min(w, int(cx) + R + 1)
        y0, y1 = max(0, int(cy) - R), min(h, int(cy) + R + 1)
        if x1 - x0 < 10 or y1 - y0 < 10:
            continue
        sub = np.nan_to_num(np.asarray(chan[y0:y1, x0:x1], dtype=np.float32))
        yy, xx = np.mgrid[y0:y1, x0:x1]
        rr = np.hypot(yy - cy, xx - cx)
        ann = (rr >= r_in) & (rr < r_out)
        if ann.sum() < 100:
            continue
        sky = float(np.median(sub[ann]))
        th = (np.degrees(np.arctan2(yy - cy, xx - cx)) % 180.0).astype(int)
        vals = sub[ann] - sky
        bins = th[ann]
        p = np.zeros(180, np.float64)
        for a in range(180):
            v = vals[bins == a]
            if v.size:
                p[a] = np.median(v)
        scale = float(np.max(np.abs(p))) or 1.0
        prof += p / scale
    folded = prof[:90] + prof[90:]
    if not np.any(folded):
        return None
    med = float(np.median(folded))
    pk = int(np.argmax(folded))
    spread = float(np.std(folded)) or 1.0
    if (folded[pk] - med) / spread < STAR_SPIKE_MIN_CONTRAST:
        return None
    return float(pk)


def spike_arms(discs, axis_deg: Optional[float]) -> list:
    """(x, y, axis_deg, length) for every disc bright enough to spike
    (STAR_SPIKE_FROM_DEX, dex read back from the disc radius); empty with no axis."""
    if axis_deg is None:
        return []
    arms = []
    for x, y, r in discs:
        d = dex_from_radius(r)
        if d < STAR_SPIKE_FROM_DEX:
            continue
        length = min(STAR_SPIKE_L0 + STAR_SPIKE_L_PER_DEX2 * (d - STAR_SPIKE_FROM_DEX) ** 2,
                     STAR_SPIKE_MAX_LEN_PX)
        arms.append((float(x), float(y), float(axis_deg), float(length)))
    return arms


def paint_arms(mask: np.ndarray, arms, half_width: float = STAR_SPIKE_HALF_WIDTH_PX,
               feather: float = STAR_SPIKE_FEATHER_PX) -> int:
    """Four feathered arms per (x, y, axis_deg, length) painted into *mask*
    in place: two full-length bars through the centre, on the axis and at
    90 deg to it. The count painted."""
    h, w = mask.shape
    n = 0
    for cx, cy, ang, length in arms:
        reach = int(np.ceil(length + half_width + 3.0 * feather))
        x0, x1 = max(0, int(cx) - reach), min(w, int(cx) + reach + 1)
        y0, y1 = max(0, int(cy) - reach), min(h, int(cy) + reach + 1)
        if x1 <= x0 or y1 <= y0:
            continue
        yy, xx = np.mgrid[y0:y1, x0:x1]
        dy, dx = (yy - cy).astype(np.float32), (xx - cx).astype(np.float32)
        a = np.radians(ang)
        ux, uy = np.cos(a), np.sin(a)
        bar = np.zeros((y1 - y0, x1 - x0), np.float32)
        for ex, ey in ((ux, uy), (-uy, ux)):
            t = dx * ex + dy * ey                       # along the bar
            pdist = np.abs(dx * -ey + dy * ex)          # across it
            across = np.where(pdist <= half_width, 1.0,
                              np.exp(-0.5 * ((pdist - half_width) / feather) ** 2))
            along = np.where(np.abs(t) <= length, 1.0,
                             np.exp(-0.5 * ((np.abs(t) - length) / feather) ** 2))
            np.maximum(bar, (across * along).astype(np.float32), out=bar)
        np.maximum(mask[y0:y1, x0:x1], bar, out=mask[y0:y1, x0:x1])
        n += 1
    return n


def paint_discs(mask: np.ndarray, discs, feather: float = STAR_MASK_FEATHER,
                feather_max: Optional[float] = None) -> int:
    """Feathered discs (x, y, r) painted into *mask* in place; the count.
    The skirt's sigma is *feather* r, at most *feather_max* px if given."""
    h, w = mask.shape
    n = 0
    for cx, cy, r in discs:
        sig = feather * r
        if feather_max is not None:
            sig = min(sig, feather_max)
        reach = int(np.ceil(r + 3.0 * sig))
        x0, x1 = max(0, int(cx) - reach), min(w, int(cx) + reach + 1)
        y0, y1 = max(0, int(cy) - reach), min(h, int(cy) + reach + 1)
        if x1 <= x0 or y1 <= y0:
            continue
        yy, xx = np.mgrid[y0:y1, x0:x1]
        d = np.hypot(yy - cy, xx - cx)
        disc = np.where(d <= r, 1.0, np.exp(-0.5 * ((d - r) / sig) ** 2)).astype(np.float32)
        np.maximum(mask[y0:y1, x0:x1], disc, out=mask[y0:y1, x0:x1])
        n += 1
    return n


def mask_from_discs(shape, discs, feather: float = STAR_MASK_FEATHER, arms=None,
                    feather_max: Optional[float] = None) -> np.ndarray:
    """The star mask a list of (x, y, r) discs describes, on a grid of
    *shape*, with the spike *arms* (spike_arms) if given."""
    mask = np.zeros(shape, np.float32)
    paint_discs(mask, discs, feather, feather_max)
    if arms:
        paint_arms(mask, arms)
    return mask


def rgb_stars(palette: np.ndarray, stars: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Palette brightness, RGB hue, inside *mask*; the palette elsewhere.

    Both images are stretched 0..1 on the same grid. Inside the mask the
    output pixel is the palette's luminance times the RGB image's chroma
    (its colour with the brightness divided out), so the star keeps the
    profile the narrowband stack gave it and takes the colour the RGB stack
    measured. A pixel where the RGB image is black has no chroma and keeps
    the palette.
    """
    lw = np.array([0.299, 0.587, 0.114], dtype=np.float32)
    lum_p = palette @ lw
    lum_s = stars @ lw
    with np.errstate(divide="ignore", invalid="ignore"):
        chroma = np.where(lum_s[:, :, None] > 1e-4, stars / np.maximum(lum_s, 1e-4)[:, :, None], 1.0)
    recol = np.clip(lum_p[:, :, None] * chroma, 0.0, 1.0)
    # Only star light sets a hue. In a disc's feathered skirt the RGB image
    # is sky, whose "colour" is per-channel offset noise; on the first M33
    # dry run that painted every skirt pink. The gate ramps in over the
    # first few percent of RGB brightness so the hue arrives with the star.
    # The floor is the larger of a fixed few percent and 5x the star image's
    # own sky noise (robust sigma of its luminance), so a noisy RGB stack
    # does not hand its grain a colour inside the discs.
    med = float(np.nanmedian(lum_s))
    sig = 1.4826 * float(np.nanmedian(np.abs(lum_s - med)))
    floor = max(STAR_CHROMA_FLOOR, med + 5.0 * sig)
    # zero at the floor, full at twice it: nothing at noise level gets a hue
    conf = np.clip((lum_s - floor) / max(floor, 1e-6), 0.0, 1.0)
    m = (np.clip(mask, 0.0, 1.0) * conf)[:, :, None]
    return np.clip(palette * (1.0 - m) + recol * m, 0.0, 1.0)


def stars_image(rgb_stacks: dict[str, np.ndarray], **compose_kw) -> np.ndarray:
    """The RGB image the star colours come from.

    R, G and B background-subtracted, star white balance on so the median
    star is neutral, and black at each channel's sky *exactly* — not a
    percentile — so sky is zero in all three and carries no colour into the
    skirts. Stretched with the palette's white percentile and softening.
    """
    opts = effective_options(**{k: v for k, v in compose_kw.items() if k in effective_options()})
    # deblur is not applied here: these planes only lend the stars a hue.
    subbed, white = _prepare({c: rgb_stacks[c] for c in ("R", "G", "B")},
                             opts["subtract_background"], opts["mesh"], opts["white_pct"],
                             ha_gain=None, white_balance="stars")
    blacks = {c: float(np.nanmedian(subbed[c])) for c in subbed}
    return compose_prepared(subbed, blacks, white, softening=opts["softening"], scnr=0.0)


def shared_white(subbed: dict[str, np.ndarray], white_pct: float) -> float:
    """The one white point every channel is stretched against: a percentile
    of the brightest primary at each pixel. Separate so a caller that blends
    after _prepare (the movie) can re-derive it from the blended planes."""
    colour = [subbed[c] for c in ("R", "G", "B") if c in subbed]
    return float(np.nanpercentile(np.maximum.reduce(colour), white_pct))


def _prepare(channels: dict[str, np.ndarray], subtract_background: bool,
             mesh: int, white_pct: float,
             ha_gain: Optional[float] = HA_GAIN,
             white_balance: str = WHITE_BALANCE,
             wb_factors: Optional[dict] = None,
             ha_ratio: Optional[float] = None,
             info: Optional[dict] = None,
             palette_gain=PALETTE_GAIN, palette_stars=None,
             palette_quiet: Optional[dict] = None, palette_arms=None,
             palette_knee=PALETTE_GAIN_KNEE_SIGMA,
             chroma_match: bool = False,
             chroma_sigmas: Optional[dict] = None,
             palette_starless: Optional[dict] = None) -> tuple[dict, float]:
    """Background-subtract every channel and find the shared white point.

    Factored out of compose() because the per-channel exports have to be the
    exact same pixels on the exact same scale — a channel JPEG rendered against
    its own white point would look nothing like its contribution to the
    composite, which defeats the point of being able to inspect it.

    *info*, if given, receives what was measured here: "wb" (the white-balance
    info, factors included), "ha_ratio" and "palette_gain" (the {role: factor}
    applied, measured when gain=hubble). A raw/denoised pair passes the raw
    set's back in as wb_factors / ha_ratio / palette_gain so both share one
    balance, blend and gain. *palette_quiet* is the denoised set, when the
    caller has it, for the gain's faint-star search (join_quiet_stars).
    *palette_starless* ({role: starless plane, sky in, the learned split of
    the same channels) sends the gain through palette_gain_split instead:
    no discs, the star layer back neutral; info["palette_star_layer"] is
    that layer, info["palette_star_source"] "learned".
    """
    if subtract_background:
        subbed = {k: _remove_gradient(v, mesh, info=info, name=k) for k, v in channels.items()}
    else:
        subbed = {k: v - float(np.nanmedian(v)) for k, v in channels.items()}
    if "LSYN" in channels and "LSYN_REF" in channels:
        # The deconvolved synthetic luminance takes its REFERENCE's background,
        # not its own: a background model fitted to the sharpened frame differs
        # from one fitted to the unsharpened frame wherever the network moved
        # flux, and that difference would ride into the gain as brightness the
        # network never produced. Same background, same black: the ratio is
        # the deconvolution and nothing else.
        bg = channels["LSYN_REF"] - subbed["LSYN_REF"]
        subbed["LSYN"] = channels["LSYN"] - bg
    # Balance BEFORE the Ha blend: the excess is measured against R and added
    # to R, so scaling R first changes the ratio and the subtraction together
    # and the excess itself is unchanged; balancing afterwards would rescale it.
    # The white balance is MEASURED FROM THE DATA, so it is one more thing a
    # series has to share rather than recompute. Pass wb_factors to pin it.
    # Found 2026-10-09: a raw/denoised pair rendered with wb=stars measured
    # the balance separately on each, and the denoiser moved the stars' colours
    # enough to swing the factors by a third (ngc7320 R 1.189 -> 0.822, B 1.323
    # -> 1.769). The denoised frame came out strongly blue and it read exactly
    # like the model wrecking the colour. It was the renderer. On ngc2146 it
    # was worse: star_white_balance found too few usable stars on the denoised
    # frame, returned the identity, and that frame got no balance at all while
    # its raw counterpart got R 1.176 / B 1.403. Same class of error the black
    # point comment above describes, one layer up.
    # The colour planes to one star width (match_colour_widths), before the
    # balance and the Ha blend: the balance is measured in apertures and
    # does not care, but the Ha excess is measured against R, so R has to
    # be its final self first. chroma_match measures (the raw set);
    # chroma_sigmas pins what was measured (every other set of the series).
    cm_info: dict = {}
    if chroma_match or chroma_sigmas:
        subbed = match_colour_widths(subbed, sigmas=chroma_sigmas, info=cm_info)
    subbed, wb_info = apply_white_balance(subbed, white_balance, wb_factors)
    # Palette gain (PALETTE_GAIN): after the balance, which it never shares a
    # recipe with. The white point is taken BEFORE the gain: the p99.95 white
    # is the stars, and a filter scaled up carries its stars up with it, so a
    # white taken after would rise with the gain and darken the whole picture
    # (IC 410 at gain=hubble: white 124 -> 266 ADU, the nebula at half its
    # brightness). The gain is a tone, not an exposure; stars in a scaled-up
    # plane clip harder, which they did anyway.
    white_before = shared_white(subbed, white_pct)
    gain_info: dict = {}
    star_layer = None
    if palette_starless and palette_gain is not None:
        # the starless planes on the SAME subtraction as their channels
        sl = {c: np.asarray(palette_starless[c], dtype=np.float32)
              - (np.asarray(channels[c], dtype=np.float32) - np.asarray(subbed[c], dtype=np.float32))
              for c in palette_starless if c in subbed and c in channels}
        subbed, gain_used, star_layer = palette_gain_split(subbed, sl, palette_gain,
                                                           info=gain_info, knee=palette_knee)
    else:
        subbed, gain_used = apply_palette_gain(subbed, palette_gain, star_discs=palette_stars,
                                               info=gain_info, quiet=palette_quiet,
                                               star_arms=palette_arms, knee=palette_knee)
    if gain_used:
        _logger.info("Palette gain: %s", describe_palette_gain(gain_used))
    # HALRGB: the blend happens here, on subtracted linear data, so the
    # shared white point and every per-channel export see the blended R.
    # ha_gain=None leaves it to the caller (the movie pins one ratio for
    # every depth); 0 adds only the excess map, for inspection.
    ratio = None
    if ha_gain is not None:
        subbed, ratio = apply_ha_blend(subbed, ha_gain, ha_ratio)
    if info is not None:
        info.update({"wb": wb_info, "ha_ratio": ratio, "palette_gain": gain_used,
                     "palette_stars": gain_info.get("star_discs"),
                     "palette_arms": gain_info.get("star_arms"),
                     "palette_knee": gain_info.get("palette_knee"),
                     "palette_star_source": gain_info.get("star_source", "discs") if gain_used else None,
                     "palette_star_layer": star_layer,
                     "chroma_match": cm_info.get("chroma_match")})
    return subbed, (white_before if gain_used else shared_white(subbed, white_pct))



# --- auto stretch -----------------------------------------------------------
#
# The by-hand NGC 7380 HOO stretch of 2026-09-12 came down to three decisions,
# two of which were measurements: (1) a channel with faint signal just above
# its sky needs black placed a margin BELOW sky or that signal is clipped, (2) a
# channel with nothing near its sky must have black AT sky or the harder curve
# lifts its noise into a colour cast (O-III made the whole background teal),
# (3) the softening sets how hard the faint end is pushed. auto_stretch()
# measures (1) and (2) from each channel against a pure-noise sky model and
# turns (3) into a brightness target for the faint end.
#
# The measurement is made on a BINNED image, not per pixel. Faint nebulosity
# sits at a fraction of a sigma per pixel — invisible in a per-pixel histogram,
# where the first version of this rule measured 0.0% faint signal on IC 1396,
# whose whole field is 1-5 sigma emission — but a viewer sees the picture at
# thumbnail scale, where 16x16 pixels average and that fraction of a sigma
# becomes several. So the field is block-averaged AUTO_BIN on a side, and
# "faint" means what stands above the noise of that image.
#
# Noise model: sky pixels are symmetric about the sky level and signal only adds
# on the positive side, so the negative half of the histogram is pure noise. Its
# MAD gives sigma without nebulosity inflating it, and its count, doubled, is
# the number of sky pixels; the excess over that model on the positive side is
# the fraction of the field carrying signal.
AUTO_BIN = 16                  # block size the field is averaged over
AUTO_FAINT_BAND = (1.0, 4.0)   # binned sigma above sky that "faint signal" is
AUTO_BRIGHT_SIGMA = 4.0        # ...and above which it is "bright"
AUTO_MARGIN_SIGMA = 0.5        # full black margin below sky, in PER-PIXEL sigma
AUTO_MARGIN_GATE = 0.03        # faint fraction below which margin is 0
AUTO_MARGIN_FULL = 0.25        # ...and above which it is the full margin
AUTO_FAINT_TARGET = 0.15       # output (of white) for sky + 2 binned sigma
AUTO_BRIGHT_CAP = 0.90         # p90 of the bright signal may not exceed this
AUTO_SOFT_RANGE = (0.002, 0.2)


def _asinh_out(y, soft: float):
    return np.arcsinh(y / soft) / np.arcsinh(1.0 / soft)


def _solve_soft(y: float, target: float, lo: float, hi: float) -> float:
    """Softening at which the asinh curve maps y to target; monotone, bisect.

    Output falls as softening rises, so if even the hardest curve is too dim
    the answer is lo, and if the softest is still too bright it is hi.
    """
    if _asinh_out(y, lo) <= target:
        return lo
    if _asinh_out(y, hi) >= target:
        return hi
    for _ in range(60):
        mid = (lo * hi) ** 0.5
        if _asinh_out(y, mid) > target:
            lo = mid
        else:
            hi = mid
    return (lo * hi) ** 0.5


def _block_mean(a: np.ndarray, b: int) -> np.ndarray:
    h, w = (a.shape[0] // b) * b, (a.shape[1] // b) * b
    return np.nanmean(a[:h, :w].reshape(h // b, b, w // b, b), axis=(1, 3))


AUTO_SKY_TILES = 8             # tiles per side for the clean-sky search
AUTO_SKY_QUARTILE = 0.25       # sky = median of the darkest quarter of tile medians
AUTO_CLEAN_MIN = 0.15          # fewer tiles than this at sky = "no clean sky"


def clean_sky(chan: np.ndarray, bin_factor: int = AUTO_BIN) -> dict:
    """Sky level from the darkest part of the field, and how much of the field is sky.

    sep's global background is the level of the whole field, which on a target
    that fills it (IC 1396, squid, NGC 5907: auto_stretch's three failures,
    652f8c9) is nebula, not sky, so black landed at the binned median. Here
    the binned field is cut into AUTO_SKY_TILES^2 tiles and sky is the median
    of the darkest quarter of tile medians. "clean_fraction" is the share of
    tiles whose median sits within the noise of that sky; below
    AUTO_CLEAN_MIN the answer is flagged rather than trusted, so an automatic
    publish can refuse instead of guessing.
    """
    a = np.ascontiguousarray(chan.astype(np.float32))
    binned = _block_mean(a, bin_factor)
    h, w = binned.shape
    t = AUTO_SKY_TILES
    th, tw = max(1, h // t), max(1, w // t)
    meds = np.array([np.nanmedian(binned[i * th:(i + 1) * th, j * tw:(j + 1) * tw])
                     for i in range(t) for j in range(t)
                     if binned[i * th:(i + 1) * th, j * tw:(j + 1) * tw].size])
    meds = meds[np.isfinite(meds)]
    k = max(1, int(round(AUTO_SKY_QUARTILE * meds.size)))
    sky = float(np.median(np.sort(meds)[:k]))
    # The tolerance for "this tile is sky" comes from the NOISE, measured on
    # neighbouring-pixel differences, which structure does not inflate. A sigma
    # from the histogram around the darkest tiles includes the nebula's own
    # ripples on a field it fills, and then every tile passes as sky.
    sub = a[::2, ::2]
    dif = np.diff(sub, axis=1).ravel()
    dif = dif[np.isfinite(dif)]
    sigma_px = max(1.4826 * float(np.median(np.abs(dif - np.median(dif)))) / np.sqrt(2.0), 1e-6) \
        if dif.size else 1e-6
    tile_px = th * tw * bin_factor * bin_factor
    tol = 3.0 * sigma_px / np.sqrt(max(tile_px, 1)) + 1.0 * sigma_px / bin_factor
    clean = float(np.mean(meds <= sky + tol)) if meds.size else 0.0
    return {"sky": sky, "sigma_px_noise": sigma_px, "clean_fraction": clean,
            "confident": clean >= AUTO_CLEAN_MIN}


def sky_noise_model(chan: np.ndarray, bin_factor: int = AUTO_BIN,
                    sky: Optional[float] = None) -> dict:
    """Sky level, per-pixel and binned noise, and the faint/bright signal
    fractions of one background-subtracted channel. *sky* overrides sep's
    whole-field estimate (clean_sky passes its darkest-tiles level)."""
    import sep
    from math import erf, sqrt

    def phi(v):
        return 0.5 * (1.0 + erf(v / sqrt(2.0)))

    a = np.ascontiguousarray(chan.astype(np.float32))
    binned = np.ascontiguousarray(_block_mean(a, bin_factor).astype(np.float32))
    if sky is None:
        box = max(8, min(64, min(binned.shape) // 8))
        sky = float(sep.Background(binned, bw=box, bh=box).globalback)

    # Per-pixel sigma, negative side, on a strided subsample of the full field.
    px = a[::4, ::4].ravel()
    px = px[np.isfinite(px)] - sky
    neg = -px[px < 0]
    sigma_px = max(1.4826 * float(np.median(neg)) if neg.size else float(np.std(px)), 1e-6)

    zb = binned.ravel()
    zb = zb[np.isfinite(zb)] - sky
    negb = -zb[zb < 0]
    sigma_b = max(1.4826 * float(np.median(negb)) if negb.size else float(np.std(zb)), 1e-6)
    zb = zb / sigma_b
    n_total = zb.size
    n_sky = 2 * negb.size
    lo, hi = AUTO_FAINT_BAND
    faint = max(0.0, int(np.count_nonzero((zb >= lo) & (zb < hi))) - n_sky * (phi(hi) - phi(lo))) / n_total
    bright_px = zb[zb >= AUTO_BRIGHT_SIGMA]
    bright = max(0.0, bright_px.size - n_sky * (1.0 - phi(AUTO_BRIGHT_SIGMA))) / n_total
    bright_p90 = float(np.percentile(bright_px, 90)) * sigma_b + sky if bright_px.size else None
    return {"sky": sky, "sigma": sigma_px, "sigma_binned": sigma_b,
            "faint_fraction": faint, "bright_fraction": bright, "bright_p90": bright_p90}


def auto_stretch(subbed: dict[str, np.ndarray], white: float,
                 lum: Optional[str] = None, log=None) -> dict:
    """Per-channel black points and one softening, chosen from the data.

    Returns {"blacks": {chan: ADU}, "softening": float, "channels": {chan:
    diagnostics}, "dominant": chan, "anchors": {...}}. The caller applies the
    same values to the raw and the denoised set, exactly as it would with
    hand-chosen ones.
    """
    diag = {c: sky_noise_model(a) for c, a in subbed.items()
            if c not in DERIVED_PLANES}
    blacks = {}
    for c, d in diag.items():
        t = (d["faint_fraction"] - AUTO_MARGIN_GATE) / (AUTO_MARGIN_FULL - AUTO_MARGIN_GATE)
        k = AUTO_MARGIN_SIGMA * float(np.clip(t, 0.0, 1.0))
        d["margin_sigma"] = k
        blacks[c] = d["sky"] - k * d["sigma"]
        d["black"] = blacks[c]

    # The softening is one number for every channel, so it is set from the
    # channel that carries the picture: the luminance when there is one, else
    # the channel with the most signal.
    if lum and lum in diag:
        dom = lum
    else:
        dom = max(diag, key=lambda c: diag[c]["faint_fraction"] + diag[c]["bright_fraction"])
    d = diag[dom]
    span = max(white - blacks[dom], 1e-6)
    faint_adu = d["sky"] + 2.0 * d["sigma_binned"]
    y_faint = (faint_adu - blacks[dom]) / span
    lo, hi = AUTO_SOFT_RANGE
    soft = _solve_soft(y_faint, AUTO_FAINT_TARGET, lo, hi)
    anchors = {"faint_adu": faint_adu, "soft_from_faint": soft}
    if d["bright_p90"] is not None and d["bright_fraction"] > 1e-3:
        y_bright = min((d["bright_p90"] - blacks[dom]) / span, 1.0)
        if _asinh_out(y_bright, soft) > AUTO_BRIGHT_CAP:
            soft = max(soft, _solve_soft(y_bright, AUTO_BRIGHT_CAP, lo, hi))
        anchors.update({"bright_adu": d["bright_p90"],
                        "bright_out": float(_asinh_out(y_bright, soft))})
    anchors["faint_out"] = float(_asinh_out(y_faint, soft))
    if log:
        for c in sorted(diag):
            x = diag[c]
            log(f"    {c}: sky {x['sky']:+.3f} sigma {x['sigma']:.3f} (binned {x['sigma_binned']:.3f}) "
                f"faint {100*x['faint_fraction']:.1f}% bright {100*x['bright_fraction']:.1f}% -> "
                f"margin {x['margin_sigma']:.2f} sigma, black {x['black']:+.3f} ADU")
        b = anchors.get("bright_out")
        log(f"    softening {soft:.4f} from {dom}: sky+2 binned sigma ({faint_adu:.2f} ADU) -> "
            f"{anchors['faint_out']:.2f} of white" + (f", bright p90 -> {b:.2f}" if b is not None else ""))
    return {"blacks": blacks, "softening": float(soft), "channels": diag,
            "dominant": dom, "anchors": anchors}


def measure_stretch(subbed: dict[str, np.ndarray], blacks: dict[str, float],
                    white: float, softening: float, lum: Optional[str] = None,
                    fm: Optional[dict] = None) -> dict:
    """What a stretch DOES to this field, in units that carry across targets.

    black_pct=60 on a galaxy and on a field-filling nebula are unrelated
    stretches, so a pick cannot be stored as its percentiles
    (docs/AUTO_STRETCH_PLAN.md, phase 0). Measured instead:
      margin_sigma   per channel, how far black sits below sky in per-pixel sigma
                     (negative = above sky, clipping noise and faint signal)
      faint_out      output level (0..1) of sky + 2 binned sigma, dominant channel
      bright_out     output level of the bright signal's p90, dominant channel
      sky_out        output level of the sky itself, dominant channel
      ext_p10_out / ext_p50_out
                     output level of the faint / typical extended-signal pixel
      ext_clip      fraction of extended (non-star) signal at or above white
      star_clip      fraction of star-mask pixels at or above white
    *subbed* is what _prepare returns (background-subtracted, balanced,
    Ha-blended); *blacks*/*white*/*softening* are the stretch being measured.
    *fm* is a field_model() of the same *subbed*, to skip recomputing it.
    """
    fm = fm if fm is not None else field_model(subbed, lum)
    diag, dom, colour, is_star, ext = fm["diag"], fm["dominant"], fm["colour"], fm["is_star"], fm["ext"]
    d = diag[dom]
    span = max(white - blacks[dom], 1e-6)

    def out(adu):
        return float(_asinh_out(float(np.clip((adu - blacks[dom]) / span, 0.0, 1.0)), softening))

    clipped = colour >= white
    n_ext, n_star = int(ext.sum()), int(is_star.sum())
    # How bright the object itself is drawn: the faint and typical pixel of the
    # extended signal in the dominant channel. Picks put black ABOVE sky
    # (ngc6946: +0.5 sigma), where sky + 2 binned sigma reads 0 for every
    # candidate and stops discriminating.
    ext_vals = subbed[dom][ext] if n_ext else np.empty(0, np.float32)
    ext_q = {q: float(np.percentile(ext_vals, q)) for q in (10, 50)} if ext_vals.size else {}
    return {
        "dominant": dom,
        "margin_sigma": {c: float((x["sky"] - blacks[c]) / x["sigma"]) for c, x in diag.items()},
        "sky_out": out(d["sky"]),
        "faint_out": out(d["sky"] + 2.0 * d["sigma_binned"]),
        "bright_out": out(d["bright_p90"]) if d["bright_p90"] is not None else None,
        "ext_p10_out": out(ext_q[10]) if ext_q else None,
        "ext_p50_out": out(ext_q[50]) if ext_q else None,
        "ext_fraction": n_ext / float(colour.size),
        "ext_clip": float((clipped & ext).sum() / n_ext) if n_ext else None,
        "star_clip": float((clipped & is_star).sum() / n_star) if n_star else None,
        "softening": float(softening),
        "faint_fraction": d["faint_fraction"], "bright_fraction": d["bright_fraction"],
        "stars": fm["stars"], "clean_fraction": d["clean_fraction"],
    }


def field_model(subbed: dict[str, np.ndarray], lum: Optional[str] = None) -> dict:
    """The field as the stretch sees it: per-channel sky and noise, the
    dominant channel, the brightest-primary plane, the star mask and the
    extended-signal mask. Shared by measure_stretch and auto_stretch_v2 so a
    stretch is chosen and scored against the same masks."""
    diag = {}
    for c, a in subbed.items():
        if c in DERIVED_PLANES:
            continue
        cs = clean_sky(a)
        diag[c] = {**sky_noise_model(a, sky=cs["sky"]), "clean_fraction": cs["clean_fraction"],
                   "confident": cs["confident"]}
    if lum and lum in diag:
        dom = lum
    else:
        dom = max(diag, key=lambda c: diag[c]["faint_fraction"] + diag[c]["bright_fraction"])
    d = diag[dom]
    colour = np.maximum.reduce([subbed[c] for c in ("R", "G", "B") if c in subbed])
    stars, sinfo = star_mask(subbed[dom])
    is_star = stars > 0.5
    # Extended signal: off the stars, in blocks of the DOMINANT channel that
    # stand 3 binned sigma above sky. Binned, not per pixel: on a faint nebula
    # a per-pixel cut keeps only the brightest ~1% of the object, which is the
    # part that clips (bubble read 97% "clipped"). Same channel the output
    # levels are read from, or the mask and the levels disagree.
    b = AUTO_BIN
    sig = _block_mean(subbed[dom], b) > d["sky"] + 3.0 * d["sigma_binned"]
    blocks = np.zeros(colour.shape, bool)
    bh, bw = sig.shape
    blocks[:bh * b, :bw * b] = np.repeat(np.repeat(sig, b, axis=0), b, axis=1)
    return {"diag": diag, "dominant": dom, "colour": colour, "is_star": is_star,
            "ext": (~is_star) & blocks, "stars": sinfo.get("stars", 0)}


# --- auto stretch v2 (docs/AUTO_STRETCH_PLAN.md, phase 1) -------------------
#
# The stretch is set by three TARGETS in output units, the same units the
# labels are measured in (measure_stretch), so a pick on one target can be
# applied to another: where black sits against sky (margin, per-pixel sigma;
# negative = above sky), what share of the object may clip (ext_clip, stars
# excluded -- they may clip), and how bright the object's bright p90 is drawn
# (bright_out). Defaults per class are the medians of the owner's picks as of
# 2026-10-16 (local/stretch_labels.json); scripts/stretch_benchmark.py scores
# them leave-one-out and prints the values to put here.
STRETCH_TARGETS = {
    # m33, ngc7320 (owner): margins -0.3..-0.8, object clip 0.4-0.7%, bright 0.58-0.76
    "broadband": {"margin": -0.45, "ext_clip": 0.005, "bright_out": 0.65, "sky_max": 0.08},
    # ngc7380, sh2-92, bubble, ic1396 (owner): margins +0.5..-0.5, bright 0.58-1.0
    "narrowband": {"margin": -0.2, "ext_clip": 0.006, "bright_out": 0.85, "sky_max": 0.08},
}
# sky_max (2026-11-04): the field's median pixel may not be drawn above this
# share of white. The bright_out target was taken from fields with a compact
# object on sky; on a field-filling nebula (Melotte 15) "bright p90" is most
# of the field, the softening solved for it put the sky at 39 % grey, and QC
# refused; with the white floored at the stars the solver still ran to its
# hardest curve and the median sat at 12-13 %. The owner's published
# pictures (the routine stretch, softening 0.025) have their median at
# 5-6 %; 0.08 lets the final go a notch harder and no further.
NARROWBAND_RECIPES = frozenset({"HOO", "SHO", "HSO", "HSS"})


def stretch_class(recipe: str) -> str:
    return "narrowband" if str(recipe).upper().replace("_NOFLAT", "") in NARROWBAND_RECIPES \
        else "broadband"


def auto_stretch_v2(subbed: dict[str, np.ndarray], cls: str = "broadband",
                    targets: Optional[dict] = None, lum: Optional[str] = None,
                    fm: Optional[dict] = None, white_floor: Optional[float] = None,
                    black_floor: Optional[dict] = None, soft_floor: Optional[float] = None) -> dict:
    """Blacks, white and softening that hit the class's targets on this field.

    -> {"blacks", "white", "softening", "confident", "why", "targets", "fm",
    "white_rule"}. "confident" is False when the dominant channel has no
    clean sky or the field has no extended signal to set the white from; the
    stretch is still returned (sky-anchored, white at a percentile) but
    should not be published unattended.

    *white_floor* (2026-11-04): the white never sits below it. The render
    passes the routine's shared white (the 99.95th percentile of every
    pixel, the stars, taken before any palette gain). The ext_clip rule sets
    white from the object's own brightest pixels, which on the owner's label
    fields (a compact object on sky) landed at the stars anyway; on a
    field-filling nebula it landed at 11-12 ADU against the stars' 100-114
    (Melotte 15, IC 410, the first finals), every channel the palette gain
    had lifted blew past it, and the owner's verdict was the routine's look.
    *black_floor* ({channel: ADU}, the routine's sky-anchored blacks): a
    black is never put ABOVE it. The class margins (-0.2 / -0.45 sigma, black
    above sky) were the medians of picks on raw-noise renders; the final is
    the learned composite, whose sky noise is a tenth of the raw's, so a
    black above the sky there blacks out the whole sky (IC 410's first final:
    10 % of the field at pure black). The routine's black, half a raw sigma
    below sky, is the one the owner has looked at every morning.
    *soft_floor* (the routine's softening, 0.025): the softening is never
    below it, so the final is never a HARDER stretch than the routine
    render. Shown the two side by side (2026-11-04, the final at the 8 %
    median ceiling against the routine's 5 %), the owner preferred the
    routine. With the three floors the final is the routine's stretch on an
    ordinary field; the solver can still make it softer, never harder.
    """
    t = dict(STRETCH_TARGETS[cls], **(targets or {}))
    fm = fm if fm is not None else field_model(subbed, lum)
    diag, dom, colour, ext = fm["diag"], fm["dominant"], fm["colour"], fm["ext"]
    why = []
    blacks = {c: d["sky"] - t["margin"] * d["sigma"] for c, d in diag.items()}
    black_rule = "margin"
    if black_floor:
        held = {c: float(black_floor[c]) for c in blacks if c in black_floor and blacks[c] > black_floor[c]}
        if held:
            blacks.update(held)
            black_rule = "floor"
    if not diag[dom]["confident"]:
        if black_floor:
            # the sky estimate is doubtful, but the blacks cannot sit above
            # the routine's and the median ceiling holds them from below: a
            # note ("softening..." prefix keeps it a note), not a fault
            why.append("softening note: no clean sky in %s (%.0f%% of tiles at sky); "
                       "blacks bounded by the routine's" % (dom, 100 * diag[dom]["clean_fraction"]))
        else:
            why.append("no clean sky in %s (%.0f%% of tiles at sky)"
                       % (dom, 100 * diag[dom]["clean_fraction"]))

    # White: the object may clip by ext_clip, stars by whatever it takes.
    vals = colour[ext]
    if vals.size >= 1000:
        white = float(np.percentile(vals, 100.0 * (1.0 - t["ext_clip"])))
    else:
        why.append("no extended signal to set white from")
        white = shared_white(subbed, 99.9)
    white = max(white, max(blacks[c] for c in ("R", "G", "B") if c in blacks)
                + 10.0 * diag[dom]["sigma"])
    white_rule = "ext_clip"
    if white_floor is not None and white < float(white_floor):
        white, white_rule = float(white_floor), "floor"

    # Softening: draw the dominant channel's bright p90 at bright_out.
    d = diag[dom]
    lo, hi = AUTO_SOFT_RANGE
    if d["bright_p90"] is not None and d["bright_fraction"] > 1e-4:
        y = float(np.clip((d["bright_p90"] - blacks[dom]) / max(white - blacks[dom], 1e-6), 0, 1))
        soft = _solve_soft(y, t["bright_out"], lo, hi)
        if soft in (lo, hi):
            why.append("softening at its %s limit: bright p90 cannot reach %.2f"
                       % ("hard" if soft == lo else "soft", t["bright_out"]))
    else:
        soft = SOFTENING
        why.append("no bright signal; default softening")
    # The field's MEDIAN pixel (the sky where there is sky, the nebula where
    # it fills the frame; what render_qc reads as the sky's grey) may not be
    # drawn above sky_max: a harder curve for the object is not worth a grey
    # picture (output falls as softening rises). The sky's own level would
    # not do: with black at or above sky it maps to 0 by construction while
    # the noise above black is stretched to 20 % grey (IC 410 at the floor,
    # softening 0.002).
    median = float(np.median(subbed[dom]))
    y_med = float(np.clip((median - blacks[dom]) / max(white - blacks[dom], 1e-6), 0, 1))
    if t.get("sky_max") is not None and _asinh_out(y_med, soft) > t["sky_max"]:
        soft = max(soft, _solve_soft(y_med, t["sky_max"], lo, hi))
        if _asinh_out(y_med, soft) > t["sky_max"] + 1e-6:
            # even the softest curve draws the median pixel above the band:
            # the field has no sky to hold down, and the stretch is not one
            # to publish unattended (not a "softening" note on purpose)
            why.append("the median pixel sits at %.2f of white at the softest curve: no sky to hold down"
                       % _asinh_out(y_med, soft))
        else:
            why.append("softening raised for the sky: the median pixel would sit above %.2f" % t["sky_max"])
    soft_rule = "solved"
    if soft_floor is not None and soft < float(soft_floor):
        soft, soft_rule = float(soft_floor), "floor"
        why.append("softening held at the routine's %.4f: the final is never harder than the routine"
                   % soft)
    return {"blacks": blacks, "white": white, "softening": float(soft),
            "confident": not why or all(w.startswith("softening") for w in why),
            "why": why, "targets": t, "dominant": dom, "fm": fm,
            "white_rule": white_rule, "black_rule": black_rule, "soft_rule": soft_rule,
            "sky_out": float(_asinh_out(y_med, soft))}


# ------------------------------------------------------------------ render QC (D1)
# docs/AUTOMATION_PLAN.md D1 (2026-10-30): is this composite publishable
# unattended, or does it need a hand? Every check is on the finished 0..1 RGB
# and the stretch that made it; the numbers are the bands the owner's
# hand-approved renders sat in (STRETCH_TARGETS) plus the failure classes
# seen this autumn: a black-crushed sky (IC 1396 at black_pct 65), a lit
# channel over the sky (the brown M1 sky, 2026-10-25), a red bar from an
# uncropped footprint (IC 410, 2026-10-28), magenta stars under a palette gain.
# QC_BLACK_CLIP_MAX was 0.01 until 2026-11-04: the owner's published IC 410
# (the routine stretch) has 12 % of the field at pure black, the dark dust
# north-east of the Tadpoles below the sky level, and the first final of the
# same stacks failed on it at 9.6 %. A crushed SKY is caught by QC_SKY_RANGE's
# floor (the median pixel); dark nebulosity below sky is allowed to be black.
QC_SKY_RANGE = (0.01, 0.20)      # the sky's grey level, as a fraction of white
QC_BLACK_CLIP_MAX = 0.15         # share of the field at pure black (see below)
QC_WHITE_CLIP_MAX = 0.005        # share of the field at pure white (stars saturate; the field must not)
QC_CHANNEL_MEDIAN_MAX = 0.5      # a channel whose median is this bright is lit over the sky
QC_STAR_NEUTRAL_MAX = 0.15       # palettes: mean |channel difference| on the star discs


def render_qc(rgb: np.ndarray, stretch: Optional[dict] = None, cropped: bool = True,
              star_mask: Optional[np.ndarray] = None, cls: str = "broadband") -> dict:
    """-> {"pass": bool, "reasons": [str], "measures": {...}}. Pure.

    *rgb* is the finished composite (H, W, 3) in 0..1; *stretch* is
    auto_stretch_v2's result (its "confident" and "why" are the first check);
    *cropped* says the common footprint was applied (n2n_lrgb_render
    crop_common had a coverage box for every channel); *star_mask* (bool,
    H x W) lets a palette's stars be checked for neutrality.
    """
    a = np.clip(np.nan_to_num(np.asarray(rgb, dtype=np.float32)), 0.0, 1.0)
    reasons, m = [], {}
    if stretch is not None and not stretch.get("confident", False):
        why = "; ".join(str(w) for w in stretch.get("why") or []) or "no reason given"
        reasons.append("stretch not confident: " + why)
    y = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    sky = float(np.median(y))
    m["sky_grey"] = round(sky, 4)
    lo, hi = QC_SKY_RANGE
    if sky < lo:
        reasons.append("sky at %.1f%% grey: black-crushed (below %.0f%%)" % (100 * sky, 100 * lo))
    elif sky > hi:
        reasons.append("sky at %.1f%% grey: too bright (above %.0f%%)" % (100 * sky, 100 * hi))
    black = float(np.mean(np.all(a <= 0.0, axis=2)))
    white = float(np.mean(np.all(a >= 0.995, axis=2)))
    m["black_clip"], m["white_clip"] = round(black, 5), round(white, 5)
    if black > QC_BLACK_CLIP_MAX:
        reasons.append("%.1f%% of the field clipped to black" % (100 * black))
    if white > QC_WHITE_CLIP_MAX:
        reasons.append("%.2f%% of the field saturated white" % (100 * white))
    meds = {c: float(np.median(a[:, :, i])) for i, c in enumerate("RGB")}
    m["channel_medians"] = {c: round(v, 4) for c, v in meds.items()}
    lit = [c for c, v in meds.items() if v > QC_CHANNEL_MEDIAN_MAX]
    if lit:
        reasons.append("channel %s lit over the sky (median %s)" % (
            ", ".join(lit), ", ".join("%.2f" % meds[c] for c in lit)))
    if not cropped:
        reasons.append("common footprint not applied: a stack predates the coverage box "
                       "(--force rebuilds it)")
    if star_mask is not None and cls == "narrowband":
        sm = np.asarray(star_mask, dtype=bool)
        if sm.shape == a.shape[:2] and sm.any():
            px = a[sm]
            diff = np.maximum.reduce([np.abs(px[:, 0] - px[:, 1]), np.abs(px[:, 1] - px[:, 2]),
                                      np.abs(px[:, 0] - px[:, 2])])
            tint = float(np.mean(diff))
            m["star_tint"] = round(tint, 4)
            if tint > QC_STAR_NEUTRAL_MAX:
                reasons.append("stars not neutral on the palette (mean channel difference %.2f)" % tint)
    return {"pass": not reasons, "reasons": reasons, "measures": m}


def effective_options(**overrides) -> dict:
    """Every compose() display knob with its default filled in.

    The command parser only carries the options the user actually typed, so a
    record built from it says nothing about the settings that did most of the
    work. Reproducing a render means knowing all of them.
    """
    opts = {"black_pct": BLACK_PCT, "white_pct": WHITE_PCT,
            "softening": SOFTENING, "mesh": BG_MESH_FRACTION,
            "subtract_background": SUBTRACT_BACKGROUND, "scnr": SCNR_AMOUNT,
            "ha_gain": HA_GAIN, "white_balance": WHITE_BALANCE,
            "deblur": DEBLUR_ITERS, "dering": DEBLUR_DERING, "method": DEBLUR_METHOD,
            "palette_gain": PALETTE_GAIN, "tone": TONE}
    opts.update({k: v for k, v in overrides.items() if k in opts})
    return opts


def describe_options(opts: dict, scale: int = 1) -> str:
    """One line of compose settings, in the spelling the command accepts."""
    parts = [f"black={opts['black_pct']:g}", f"white={opts['white_pct']:g}",
             f"soft={opts['softening']:g}"]
    if str(opts.get("white_balance", "none")).lower() not in ("none", ""):
        parts.append(f"wb={opts['white_balance']}")
    if opts.get("subtract_background", True):
        parts.append(f"mesh={opts['mesh']:g}")
    else:
        parts.append("nobg")
    if opts.get("scnr"):
        parts.append(f"scnr={opts['scnr']:g}")
    if opts.get("ha_gain", HA_GAIN) != HA_GAIN:
        parts.append(f"ha={opts['ha_gain']:g}")
    if opts.get("palette_gain"):
        parts.append(f"gain={describe_palette_gain(opts['palette_gain'])}")
    if opts.get("tone"):
        parts.append(f"tone={parse_tone(opts['tone'])}")
    if opts.get("deblur"):
        parts.append(f"deblur={int(opts['deblur'])}")
        if str(opts.get("dering", DEBLUR_DERING)).lower() != DEBLUR_DERING:
            parts.append(f"dering={opts['dering']}")
        if str(opts.get("method", DEBLUR_METHOD)).lower() != DEBLUR_METHOD:
            parts.append(f"method={opts['method']}")
    if scale and scale > 1:
        parts.append(f"scale={scale:g}")
    return "  ".join(parts)


def parse_tone(spec) -> Optional[str]:
    """`tone=` as typed -> None or "hubble"."""
    if spec is None or spec is False or str(spec).strip() == "":
        return None
    text = str(spec).strip().lower()
    if text in ("none", "off", "0"):
        return None
    if text == "hubble":
        return "hubble"
    raise ValueError(f"tone: expected hubble or none, got {spec!r}")


def tone_knee(tone) -> float:
    """The palette gain's noise knee a tone asks for (PALETTE_GAIN_KNEE_SIGMA
    when there is no tone)."""
    return float(TONE_HUBBLE["knee_sigma"]) if parse_tone(tone) == "hubble" else PALETTE_GAIN_KNEE_SIGMA


def tone_saturation(tone, default: float) -> float:
    """The chroma boost a tone wants when the caller did not choose one."""
    return float(TONE_HUBBLE["saturation"]) if parse_tone(tone) == "hubble" else float(default)


def hue_pull(rgb: np.ndarray, center: float = TONE_HUE_CENTER, width: float = TONE_HUE_WIDTH,
             target: float = TONE_HUE_TARGET, pull: float = TONE_HUE_PULL) -> np.ndarray:
    """Hues within *width* degrees of *center* moved *pull* of the way to
    *target* (full strength at the centre, tapering linearly to nothing at
    the edge of the band); value and saturation untouched, so brightness is
    kept and a grey pixel, which has no hue, is returned as it was."""
    a = np.clip(np.nan_to_num(np.asarray(rgb, dtype=np.float32)), 0.0, 1.0)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx = a.max(axis=2)
    mn = a.min(axis=2)
    d = mx - mn
    with np.errstate(divide="ignore", invalid="ignore"):
        h = np.where(mx == r, ((g - b) / d) % 6.0,
                     np.where(mx == g, (b - r) / d + 2.0, (r - g) / d + 4.0)) * 60.0
    h = np.where(d > 1e-6, h, 0.0)
    w = np.clip(1.0 - np.abs(h - center) / float(width), 0.0, 1.0)
    h2 = (h + w * (target - h) * float(pull)) % 360.0
    # HSV back to RGB with the same value (mx) and chroma (d)
    hp = h2 / 60.0
    x = d * (1.0 - np.abs(hp % 2.0 - 1.0))
    k = np.floor(hp).astype(int) % 6
    zero = np.zeros_like(d)
    sel = [k == 0, k == 1, k == 2, k == 3, k == 4, k == 5]
    r2 = np.select(sel, [d, x, zero, zero, x, d])
    g2 = np.select(sel, [x, d, d, x, zero, zero])
    b2 = np.select(sel, [zero, zero, x, d, d, x])
    out = np.dstack([r2, g2, b2]) + mn[..., None]
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def lift_sky(rgb: np.ndarray, grey: float, pct: float = TONE_SKY_PCT) -> tuple[np.ndarray, dict]:
    """A pedestal per channel that puts each channel's *pct* percentile at
    *grey*: out = t + (1 - t) chan, t chosen for that; never lowers (t >= 0).
    Per channel, so the sky comes out neutral whatever the channels' local
    skies were (see TONE)."""
    a = np.clip(np.nan_to_num(np.asarray(rgb, dtype=np.float32)), 0.0, 1.0)
    out = np.empty_like(a)
    sky_in, ped, sky_out = [], [], []
    for i in range(3):
        sky = float(np.percentile(a[..., i], pct))
        t = float(np.clip((float(grey) - sky) / max(1.0 - sky, 1e-6), 0.0, 0.9))
        out[..., i] = t + (1.0 - t) * a[..., i]
        sky_in.append(round(sky, 4)); ped.append(round(t, 4)); sky_out.append(round(sky + t * (1.0 - sky), 4))
    return np.clip(out, 0.0, 1.0), {"sky_in": sky_in, "pedestal": ped, "sky_out": sky_out}


# --- texture: local contrast on the composed picture (2026-12-20) ----------
# With the floor plane (SKY_SURFACE_MAX_DIVE) a field the nebula fills keeps
# its broad glow, which is true and flat: IC 405's ridges, which the old
# background removal had left standing on black by taking the glow (and two
# thirds of the nebula) away, sat in a wash. The owner liked the new colour
# and the old texture. This is that texture without the false background:
# the luminance's smooth part (broader than TEXTURE_SCALE of the short side,
# stars taken out first) is dimmed by *strength*, the result rescaled so the
# bright end stays where it was, and R, G and B are multiplied by the same
# ratio, so the hue does not move. It can darken a region; it cannot light
# an empty one. Stars keep their own brightness. 0 (the default) is off.
TEXTURE = 0.0
TEXTURE_SCALE = 0.05              # the smooth part: a Gaussian this share of the short side
TEXTURE_STAR_PX = 31              # a median this wide takes the stars out of the luminance
TEXTURE_STAR_FULL = 0.15          # a pixel this far above the starless luminance is all star
TEXTURE_MAX_LIFT = 1.6


def local_contrast(rgb: np.ndarray, strength: float = TEXTURE,
                   scale: float = TEXTURE_SCALE) -> np.ndarray:
    """*rgb* (0..1, composed and stretched) with the broad glow dimmed by
    *strength* (0..1) and the hue kept. See TEXTURE."""
    k = float(np.clip(strength or 0.0, 0.0, 1.0))
    if k <= 0:
        return rgb
    import cv2
    a = np.clip(np.nan_to_num(np.asarray(rgb, dtype=np.float32)), 0.0, 1.0)
    y = a @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    h, w = y.shape
    size = TEXTURE_STAR_PX if min(h, w) >= 4 * TEXTURE_STAR_PX else 3
    ys = cv2.medianBlur(np.round(y * 255).astype(np.uint8), size).astype(np.float32) / 255.0
    f = max(1, min(h, w) // 360)
    small = cv2.resize(ys, (max(1, w // f), max(1, h // f)), interpolation=cv2.INTER_AREA)
    broad = cv2.GaussianBlur(small, (0, 0), max(1.0, scale * min(h, w) / f))
    broad = cv2.resize(broad, (w, h), interpolation=cv2.INTER_CUBIC)
    yn = np.clip(ys - k * broad, 0.0, None)
    top, top_n = float(np.percentile(ys[::4, ::4], 99.5)), float(np.percentile(yn[::4, ::4], 99.5))
    gain = top / top_n if top_n > 1e-4 else 1.0
    ratio = np.clip(yn * gain / np.maximum(ys, 1e-3), 0.0, TEXTURE_MAX_LIFT)
    ratio = cv2.GaussianBlur(ratio, (0, 0), 2.0)
    star = np.clip((y - ys) / TEXTURE_STAR_FULL, 0.0, 1.0)
    ratio = ratio * (1.0 - star) + star
    return np.clip(a * ratio[:, :, None], 0.0, 1.0)


def apply_tone(rgb: np.ndarray, tone, scnr_done: float = 0.0,
               info: Optional[dict] = None) -> np.ndarray:
    """The tone's finish on a composed, stretched image (TONE): SCNR (the rest
    of TONE_HUBBLE["scnr"] beyond what *scnr_done* already applied), the hue
    pull, the sky pedestal. None returns *rgb* as it is."""
    kind = parse_tone(tone)
    if kind is None:
        return rgb
    spec = TONE_HUBBLE
    out = np.clip(np.nan_to_num(np.asarray(rgb, dtype=np.float32)), 0.0, 1.0)
    want = float(spec["scnr"])
    if want > float(scnr_done or 0.0):
        out = _scnr(out, want)
    out = hue_pull(out)
    rec = {"tone": kind}
    if float(spec["sky"]) > 0:
        out, lift = lift_sky(out, float(spec["sky"]))
        rec.update(lift)
    mid = float(spec.get("mid") or 0.0)
    if mid > 0:
        y = out @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
        p50 = float(np.percentile(y, 50))
        gamma = 1.0
        if 0.0 < p50 < mid:
            gamma = float(np.clip(np.log(mid) / np.log(p50), 0.6, 1.0))
            out = np.power(out, np.float32(gamma))
        rec.update({"mid_in": round(p50, 4), "gamma": round(gamma, 4)})
    _logger.info("Tone %s: sky %s -> %s (pedestal %s), midtone gamma %s", kind,
                 rec.get("sky_in"), rec.get("sky_out"), rec.get("pedestal"), rec.get("gamma"))
    if info is not None:
        info["tone"] = rec
    return out


def _scnr(rgb: np.ndarray, amount: float = 1.0) -> np.ndarray:
    """Average-neutral SCNR: clip green at the mean of red and blue.

        g' = min(g, (r + b) / 2)

    Almost nothing in space is genuinely green — hydrogen is red, reflection
    nebulae and hot stars are blue, and there is no strong broadband green
    emitter — so a green-dominant pixel is nearly always sky glow, a residual
    gradient, or per-channel noise. That is what makes this better than a global
    colour balance: it is one-sided. Pixels that were never green-dominant are
    returned untouched, so the operation costs nothing where there was nothing
    wrong, and it cannot introduce a magenta cast of its own the way scaling the
    whole green channel down would.

    *amount* blends toward the clipped result (PixInsight's amount slider), so
    partial strengths are available for palettes where green carries real signal.
    """
    g = rgb[:, :, 1]
    neutral = 0.5 * (rgb[:, :, 0] + rgb[:, :, 2])
    limited = np.minimum(g, neutral)
    if amount < 1.0:
        limited = g * (1.0 - amount) + limited * amount

    touched = np.isfinite(g) & np.isfinite(limited) & (limited < g)
    n = int(touched.sum())
    if n:
        _logger.info("SCNR (amount %.2f): green reduced on %.1f%% of pixels, "
                     "median cut %.3f", amount, 100.0 * n / g.size,
                     float(np.median((g - limited)[touched])))
    else:
        _logger.info("SCNR (amount %.2f): no green-dominant pixels; no change",
                     amount)

    out = rgb.copy()
    out[:, :, 1] = limited
    return out


def _deblurred(channels: dict[str, np.ndarray], iters,
               dering: str = DEBLUR_DERING,
               method: str = DEBLUR_METHOD) -> dict[str, np.ndarray]:
    """The channel set deconvolved (see DEBLUR_ITERS), or itself for deblur=0."""
    if not iters or int(iters) <= 0:
        return channels
    from stacking import deblur as _deblur
    out, infos = _deblur.deblur_channels(channels, int(iters), clamp_to=str(dering).lower(),
                                         method=str(method).lower())
    for c, info in infos.items():
        if info.get("fallback"):
            _logger.warning("deblur %s: %s", c, info["fallback"])
        if info.get("why"):
            _logger.warning("deblur %s: left as stacked — %s", c, info["why"])
        elif info.get("method") == "learned":
            if info.get("kept"):
                _logger.info("deblur %s: kept as stacked (learned deconvolution is luminance-only)", c)
            elif info.get("synthetic"):
                _logger.info("deblur %s: synthetic luminance (%s), learned deconvolution, "
                             "kernel %.2f px from %d stars", c, info["synthetic"],
                             info.get("fwhm_px", 0.0), info.get("stars", 0))
            else:
                _logger.info("deblur %s: learned deconvolution, kernel %.2f px from %d stars",
                             c, info.get("fwhm_px", 0.0), info.get("stars", 0))
        elif info.get("method") == "starless":
            _logger.info("deblur %s: starless RL%d, %d stars re-rendered, %d non-stellar, "
                         "FWHM %.2f px, %.1f%% of the frame filled",
                         c, info["iters"], info.get("stars", 0), info.get("non_stellar", 0),
                         info.get("fwhm_px", 0.0), 100 * info.get("deep_frac", 0.0))
        else:
            _logger.info("deblur %s: RL%d, %d stars, FWHM %.2f px, %.2f%% of pixels",
                         c, info["iters"], info.get("stars", 0), info.get("fwhm_px", 0.0),
                         100 * info.get("deblurred_frac", 0.0))
    return out


def compose(channels: dict[str, np.ndarray], black_pct: float = BLACK_PCT,
            white_pct: float = WHITE_PCT,
            subtract_background: bool = SUBTRACT_BACKGROUND,
            softening: float = SOFTENING,
            mesh: int = BG_MESH_FRACTION,
            scnr: float = SCNR_AMOUNT,
            ha_gain: float = HA_GAIN,
            white_balance: str = WHITE_BALANCE,
            deblur: int = DEBLUR_ITERS,
            dering: str = DEBLUR_DERING,
            method: str = DEBLUR_METHOD,
            palette_gain=PALETTE_GAIN, tone=TONE) -> np.ndarray:
    """Combine channel stacks into an RGB image in 0..1.

    channels holds any of R/G/B plus an optional L, and for HALRGB an HA plane
    that _prepare folds into R and L. Every channel must already be on the
    same pixel grid — that is what the shared reference guarantees.

    deblur > 0 (the default, DEBLUR_ITERS) deconvolves first, on the linear
    stacks with their sky, which is what the kernel measurement and the
    floor model need: method=learned (default since 2026-10-21) puts the
    luminance through nn/deblur_model and leaves the colour planes as
    stacked; method=starless takes the stars off every channel, RL's the
    luminance (every plane when there is no L) and puts the stars back as
    imaged; method=rl is RL on the whole luminance. See stacking/deblur.
    """
    channels = _deblurred(channels, deblur, dering, method)
    tone = parse_tone(tone)
    if tone is not None and "L" in channels:
        raise ValueError(f"tone: {tone} is a palette finish; not for a colour recipe")
    subbed, white = _prepare(channels, subtract_background, mesh, white_pct, ha_gain,
                             white_balance, palette_gain=palette_gain,
                             palette_knee=tone_knee(tone), chroma_match="L" in channels)
    _logger.info("Compose: shared white point %.2f ADU (p%.1f)", white, white_pct)

    rgb = np.dstack([_stretch(subbed[c], black_pct, white, softening, label=c)
                     for c in ("R", "G", "B")])

    if scnr > 0.0:
        # Before the luminance substitution, not after: L then re-establishes
        # brightness, so SCNR acts purely on hue instead of darkening wherever
        # it pulled green down. Same order PixInsight uses (SCNR, then
        # LRGBCombination).
        rgb = _scnr(rgb, float(np.clip(scnr, 0.0, 1.0)))

    if "L" in subbed:
        # Classic LRGB: keep the colour from RGB, take the brightness from L.
        # Scaling by the ratio preserves hue instead of washing it out, which is
        # what simply averaging L into each channel would do.
        lum = _stretch(subbed["L"], black_pct, white, softening, label="L")
        rgb_lum = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
        with np.errstate(divide="ignore", invalid="ignore"):
            scale = np.where(rgb_lum > 1e-4, lum / np.maximum(rgb_lum, 1e-4), 0.0)
        rgb = rgb * np.clip(scale, 0.0, MAX_LUM_BOOST)[:, :, None]
    elif "LSYN" in subbed and "LSYN_REF" in subbed:
        # A set with no L whose luminance the deconvolution made (see
        # stacking/deblur.SYNTHETIC_LUM): one black for the pair, from the
        # reference, so the ratio carries only what the network moved.
        black = float(np.nanpercentile(subbed["LSYN_REF"], black_pct))
        def st(chan):
            y = np.clip((chan - black) / max(white - black, 1e-6), 0.0, 1.0)
            return np.arcsinh(y / softening) / np.arcsinh(1.0 / softening)
        _logger.info("Stretch LSYN: black %.2f ADU (p%.1f, from the reference)", black, black_pct)
        rgb = rgb * synthetic_gain(st(subbed["LSYN"]), st(subbed["LSYN_REF"]))[:, :, None]

    rgb = apply_tone(np.clip(np.nan_to_num(rgb), 0.0, 1.0), tone, scnr_done=scnr)
    return np.clip(np.nan_to_num(rgb), 0.0, 1.0)


def sky_anchored_blacks(subbed: dict[str, np.ndarray], black_sigma: float,
                        black_pct: float = BLACK_PCT, log=None,
                        gains: Optional[dict] = None,
                        sky_surface: Optional[dict] = None) -> dict[str, float]:
    """Black point per channel, anchored to the sky rather than a percentile.

    A percentile is a *relative* rule, and anything that changes the pixel
    distribution — denoising, or simply stacking deeper — moves it: on the
    2026-08-24 trunk render p65 on Ha landed 0.36 sigma above sky, inside the
    noise, so raw sky pixels read as a veil while denoised ones went black and
    the model looked as though it had eaten the nebulosity. Anchoring to
    `sky_median - black_sigma * sigma` puts black below the sky by a known
    amount in every frame of a series, which is what keeps them comparable.
    sigma comes from sep.Background, which sigma-clips, so nebulosity does not
    inflate it. black_sigma <= 0 restores the percentile rule.

    ONE offset for every channel (since 2026-10-25): black_sigma times the
    LARGEST channel's sigma, below each channel's own sky. With each channel
    offset by its own sigma the sky landed at a different output level per
    channel, and the shallowest channel's sky sat highest: m1 SHO on 5 S-II
    subs against 10 Ha and 10 O-III put the S-II sky 1.33 ADU above black
    against 1.03 and 0.95, which the saturation boost turned into a brown
    sky (RGB 54/32/25). The sky is the same grey in every channel now, and
    the noisier channel just scatters more about it; on a balanced set the
    offsets were already nearly equal and nothing changes.

    *gains* is the palette gain each channel carries ({role: factor}, from
    _prepare's info): the offset is sized by the sigma each channel had
    BEFORE its gain. A channel scaled up carries its noise up, and an offset
    sized to that put IC 410's sky at 30 % grey instead of 9 (S-II x3.9:
    offset 1.3 -> 4.8 ADU, 2026-10-28). The gain is a tone; the sky stays
    where it was, and the scaled-up channel's raw noise clips harder below
    it, which the denoised and learned composites pinned to this black do
    not show.

    *sky_surface* is _prepare's info["sky_surface"]: a channel whose
    background was the floor plane (a field the object fills) has its sky at
    0 by construction, and its median is the NEBULA. Read as sky, IC 405's Ha
    and S-II blacks sat 5 ADU into the object while O-III's sat under its real
    sky, and the sky came out blue (2026-12-20).
    """
    if black_sigma is None or black_sigma <= 0:
        return blacks_from(subbed, black_pct)
    import sep
    stats: dict[str, tuple[float, float]] = {}
    out = {}
    for c, arr in subbed.items():
        if c in DERIVED_PLANES:
            continue
        a = np.ascontiguousarray(arr.astype(np.float32))
        try:
            stats[c] = (float(np.nanmedian(a)), float(sep.Background(a).globalrms))
        except Exception:
            out[c] = float(np.nanpercentile(arr, black_pct))
    gains = gains or {}
    offset = black_sigma * max((sig / (float(gains.get(c, 1.0)) or 1.0)
                                for c, (_, sig) in stats.items()), default=0.0)
    floored = {c for c, v in (sky_surface or {}).items() if (v or {}).get("rule") == "floor_plane"}
    stats = {c: ((0.0 if c in floored else med), sig) for c, (med, sig) in stats.items()}
    for c, (med, sig) in stats.items():
        out[c] = med - offset
        if log:
            a = subbed[c]
            pct = float(np.nanmean(a <= out[c]) * 100.0)
            log(f"    {c}: sky {med:+.3f} sigma {sig:.3f} -> black {out[c]:+.3f} ADU "
                f"(shared offset {offset:.3f}; {pct:.0f}% of pixels, vs {black_pct:.0f}% "
                f"under the old rule)")
    return out


def blacks_from(subbed: dict[str, np.ndarray], black_pct: float) -> dict[str, float]:
    """The per-channel black points compose() would pick, as numbers.

    compose() decides black by percentile *per call*, which is right for one
    image and wrong for a series that has to be compared — a stacking movie, a
    raw/denoised pair — where the darkest 65% of a noisier frame is a different
    ADU. Take the blacks from the frame that should set the scale and hand
    them to compose_prepared() for every other one.
    """
    return {c: float(np.nanpercentile(subbed[c], black_pct)) for c in subbed}


def compose_prepared(subbed: dict[str, np.ndarray], blacks: dict[str, float],
                     white: float, softening: float = SOFTENING,
                     scnr: float = SCNR_AMOUNT, tone=TONE) -> np.ndarray:
    """compose() from background-subtracted channels with black and white given.

    Same curve, same SCNR order, same luminance substitution as compose(); the
    only difference is that nothing is measured from the input, so a series
    rendered through this shares one scale exactly.
    """
    def st(chan, black):
        y = np.clip((chan - black) / max(white - black, 1e-6), 0.0, 1.0)
        return np.arcsinh(y / softening) / np.arcsinh(1.0 / softening)

    rgb = np.dstack([st(subbed[c], blacks[c]) for c in ("R", "G", "B")])
    if scnr > 0.0:
        rgb = _scnr(rgb, float(np.clip(scnr, 0.0, 1.0)))
    if "L" in subbed:
        lum = st(subbed["L"], blacks["L"])
        rgb_lum = rgb @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
        with np.errstate(divide="ignore", invalid="ignore"):
            scale = np.where(rgb_lum > 1e-4, lum / np.maximum(rgb_lum, 1e-4), 0.0)
        rgb = rgb * np.clip(scale, 0.0, MAX_LUM_BOOST)[:, :, None]
    elif "LSYN" in subbed and "LSYN_REF" in subbed:
        black = blacks.get("LSYN_REF", blacks.get("LSYN", 0.0))
        rgb = rgb * synthetic_gain(st(subbed["LSYN"], black), st(subbed["LSYN_REF"], black))[:, :, None]
    rgb = apply_tone(np.clip(np.nan_to_num(rgb), 0.0, 1.0), tone, scnr_done=scnr)
    return np.clip(np.nan_to_num(rgb), 0.0, 1.0)


def cache_tag(recipe: str, use_flats: bool) -> str:
    """Cache key for a stacking run.

    Includes the flat state: flat-corrected and uncorrected channels are
    different data, and a cache that ignored the difference would let a sweep
    silently re-render the wrong ones while reporting the settings you asked
    for. Matches the naming of the rendered files.
    """
    return recipe.upper() if use_flats else f"{recipe.upper()}_noflat"


def channel_cache_path(cache_dir: Path, dso: str, tag: str, chan: str) -> Path:
    return cache_dir / f"channels_{dso}_{tag}_{chan}.npy"


def load_cached_channels(cache_dir: Path, dso: str, tag: str,
                         roles: Optional[tuple] = None) -> Optional[dict]:
    """Return the stacked channels from a previous run, or None if incomplete.

    *roles* names the cached planes to load instead of the recipe's channels
    — ("STARS_R", "STARS_G", "STARS_B") for the star-colour stacks, which
    come back keyed R/G/B.

    Stacking is ~17 minutes and the stretch is a second; caching the channels is
    what makes the display parameters worth exposing at all, because otherwise
    every tweak costs a re-stack.
    """
    if roles:
        out = {}
        for role in roles:
            f = channel_cache_path(cache_dir, dso, tag, role)
            if not f.exists():
                return None
            out[role.replace("STARS_", "")] = np.load(f)
        return out or None
    mapping = RECIPES.get(tag.upper().replace("_NOFLAT", ""))
    if mapping is None:
        return None
    out = {}
    for chan in mapping:
        f = channel_cache_path(cache_dir, dso, tag, chan)
        if not f.exists():
            if chan == "L":          # optional
                continue
            return None
        out[chan] = np.load(f)
    return out or None


def apply_rgb_stars(rgb: np.ndarray, stacks: dict[str, np.ndarray],
                    star_stacks: dict[str, np.ndarray], compose_kw: dict) -> tuple[np.ndarray, dict]:
    """Recolour the stars of a composed palette *rgb* from R/G/B stacks.

    The mask is detected on the sum of the RGB stacks: those are the stars
    that have a colour to give, and on a shallow narrowband stack (M33's
    7-sub Ha found 300 stars where the field has thousands) the palette
    plane misses most of them.
    """
    ref = star_stacks["R"] + star_stacks["G"] + star_stacks["B"]
    mask, info = star_mask(ref)
    stars = stars_image(star_stacks, **compose_kw)
    return rgb_stars(rgb, stars, mask), info


def process_dso(
    dso_dir: Path,
    recipe: str,
    progress_cb: Optional[Callable[[str], None]] = None,
    cancel_cb: Optional[Callable[[], bool]] = None,
    scale: int = 1,
    use_flats: bool = True,
    cache_dir: Optional[Path] = None,
    reuse: bool = False,
    products_dir: Optional[Path] = None,
    star_source: str = "none",
    **compose_kw,
) -> tuple[np.ndarray, dict]:
    """Stack every filter a recipe needs and return (rgb 0..1, info).

    star_source="rgb" also stacks R, G and B onto the same reference and
    recolours the stars from them (see rgb_stars); the palette is untouched
    everywhere else. The extra stacks are cached beside the channels as
    STARS_R/G/B, so `reuse` re-renders them too.

    scale > 1 bins the output, trading resolution for speed and SNR — useful for
    a quick look, but the command defaults to 1 (full resolution).

    use_flats=False drops flat correction and keeps bias+dark. Worth having
    because flats from the wrong epoch can be worse than none: dust moves and
    focus shifts, so a flat shot months after the lights may stamp in a mote the
    data never had. Measured on abell2151 (May data, July flats) the flat was
    near-neutral, +0.21% over the region in question — but that was luck, not a
    guarantee, and it is cheap to check both ways.
    """
    from stacking import stacker

    recipe = recipe.upper()
    tag = cache_tag(recipe, use_flats)
    if compose_kw.get("palette_gain") is not None:
        # Typed by filter name; compose wants it by role, which needs the recipe.
        compose_kw["palette_gain"] = palette_gain_roles(recipe, compose_kw["palette_gain"])
    if parse_tone(compose_kw.get("tone")) is not None and "L" in RECIPES.get(recipe, {}):
        raise ValueError(f"tone: {recipe} is colour, not a palette; tone= is for HOO/SHO/HSO")
    if reuse and cache_dir is not None:
        cached = load_cached_channels(cache_dir, dso_dir.name, tag)
        if cached is not None:
            if progress_cb:
                progress_cb(f"reusing cached {tag} channels "
                            f"({', '.join(sorted(cached))}) — no re-stack")
            # Binning lives on the stacking path below, which this branch skips.
            # Without this, `reuse scale=2` returned a full-resolution image
            # while the options line still said scale=2 -- the render and its
            # own description disagreeing, which is the trap the WCS block
            # further down already refuses to fall into.
            if scale > 1:
                cached = {c: stacker._downsample_mean(a, scale)
                          for c, a in cached.items()}
            star_cached = {}
            if str(star_source).lower() == "rgb":
                star_cached = load_cached_channels(cache_dir, dso_dir.name, tag,
                                                   roles=("STARS_R", "STARS_G", "STARS_B")) or {}
                if scale > 1:
                    star_cached = {c: stacker._downsample_mean(a, scale)
                                   for c, a in star_cached.items()}
            rgb = compose(cached, **compose_kw)
            star_info = None
            if str(star_source).lower() == "rgb":
                if len(star_cached) == 3:
                    rgb, star_info = apply_rgb_stars(rgb, cached, star_cached, compose_kw)
                    if progress_cb:
                        progress_cb(f"stars from RGB: {star_info['stars']} stars, "
                                    f"{100 * star_info['coverage']:.2f}% of the field")
                elif progress_cb:
                    progress_cb("stars=rgb: no cached STARS_R/G/B — run without reuse once")
            out = {"recipe": recipe, "reused": True, "stars": star_info,
                   "channels": {c: c for c in cached}, "frames": {},
                   "reference": "(cached)", "shape": rgb.shape[:2],
                   "flats": use_flats}
            if products_dir is not None:
                # The FITS are unchanged — same pixels — but the channel JPEGs
                # are rendered with the stretch, so they follow the new options.
                try:
                    out["channel_jpgs"] = save_channel_jpgs(
                        cached, products_dir, dso_dir.name, tag,
                        **{k: v for k, v in compose_kw.items() if k != "scnr"})
                except Exception:
                    _logger.exception("channel JPEG export failed")
            return rgb, out
        if progress_cb:
            progress_cb("no cached channels found — stacking")

    if recipe not in RECIPES:
        raise ValueError(f"Unknown recipe '{recipe}'. Choose one of "
                         f"{', '.join(sorted(RECIPES))}.")

    lights = sorted((f for f in dso_dir.rglob("*.fits")
                     if f.parent.name.upper() == "LIGHT"),
                    key=lambda f: f.stat().st_mtime)
    if not lights:
        raise ValueError(f"No LIGHT frames under {dso_dir}")
    by_filter = stacker.group_by_filter(lights)

    mapping = RECIPES[recipe]
    resolved: dict[str, str] = {}
    for chan, wanted in mapping.items():
        found = resolve_filter(wanted, list(by_filter))
        if found:
            resolved[chan] = found
    missing = [f"{c}={mapping[c]}" for c in mapping if c not in resolved]
    if not {"R", "G", "B"} <= set(resolved):
        raise ValueError(
            f"{recipe} needs {', '.join(mapping[c] for c in ('R','G','B'))}; "
            f"this target has {', '.join(sorted(by_filter))}. Missing: "
            f"{', '.join(missing)}")
    if "HA" in mapping and "HA" not in resolved:
        # Without Ha this recipe is LRGB under another name; say so instead
        # of rendering something that looks finished and is not what was asked.
        raise ValueError(
            f"{recipe} needs {mapping['HA']} frames; this target has "
            f"{', '.join(sorted(by_filter))}. Use LRGB, or shoot Ha first.")
    if missing and progress_cb:
        progress_cb(f"missing {', '.join(missing)} — continuing without")

    # One reference for every filter. Prefer the channel with the most frames,
    # since more frames means a better chance of a genuinely sharp one.
    ref_filter = max(set(resolved.values()), key=lambda f: len(by_filter[f]))
    ref_paths = by_filter[ref_filter]
    arcsec = stacker._get_arcsec_per_pixel()
    from fits_processing.frame_cache import load_precomputed_fwhm_stars
    ref_pre = load_precomputed_fwhm_stars(dso_dir, ref_paths, arcsec)
    ref_fwhm = {p: v[0] for p, v in ref_pre.items()}
    ref_idx = stacker._reference_index_by_fwhm(
        [ref_fwhm.get(p, 0.0) for p in ref_paths]) or 0
    ref_path = ref_paths[ref_idx]
    if progress_cb:
        progress_cb(f"shared reference: {ref_path.name} ({ref_filter})")

    ref_cal = stacker.calibration_from_config(ref_filter if use_flats else None)
    reference = stacker._load_calibrated(ref_path, ref_cal)
    ref_shape = reference.shape
    det_target = stacker._reference_control_points(stacker._despike(reference))
    if det_target is None:
        raise ValueError("Could not extract control points from the reference frame")
    reference = None

    stacks: dict[str, np.ndarray] = {}
    used: dict[str, int] = {}
    for chan in ("R", "G", "B", "L", "HA"):
        if chan not in resolved:
            continue
        filt = resolved[chan]
        if filt in used:                       # HOO points G and B at one filter
            stacks[chan] = stacks[[c for c in stacks if resolved[c] == filt][0]]
            continue
        paths = by_filter[filt]
        if progress_cb:
            progress_cb(f"{filt}: stacking {len(paths)} frames…")
        bias, dark, flat = stacker.calibration_paths_from_config(filt)
        if not use_flats:
            flat = []
        pre = load_precomputed_fwhm_stars(dso_dir, paths, arcsec)
        data, info = stacker.stack(
            paths, method=stacker.StackMethod.SIGMA_CLIP_FWHM,
            bias_paths=bias, dark_paths=dark, flat_paths=flat,
            precomputed_fwhm_stars=pre, shared_reference=(det_target, ref_shape),
            progress_cb=(lambda m, _f=filt: progress_cb(f"{_f}: {m}")) if progress_cb else None,
            cancel_cb=cancel_cb,
        )
        stacks[chan] = data if scale <= 1 else stacker._downsample_mean(data, scale)
        used[filt] = info.get("n_frames", len(paths))
        if progress_cb:
            progress_cb(f"{filt}: {used[filt]} frames stacked")

    # stars=rgb: R, G and B onto the same reference, kept apart from the
    # palette channels so a narrowband recipe never composes them.
    star_stacks: dict[str, np.ndarray] = {}
    if str(star_source).lower() == "rgb":
        for chan in ("R", "G", "B"):
            filt = resolve_filter(chan, list(by_filter))
            if not filt:
                if progress_cb:
                    progress_cb(f"stars=rgb: no {chan} frames — stars stay palette")
                star_stacks = {}
                break
            if filt in used and chan in stacks and resolved.get(chan) == filt:
                star_stacks[chan] = stacks[chan]          # LRGB already stacked it
                continue
            paths = by_filter[filt]
            if progress_cb:
                progress_cb(f"{filt}: stacking {len(paths)} frames for star colour…")
            bias, dark, flat = stacker.calibration_paths_from_config(filt)
            if not use_flats:
                flat = []
            pre = load_precomputed_fwhm_stars(dso_dir, paths, arcsec)
            data, info = stacker.stack(
                paths, method=stacker.StackMethod.SIGMA_CLIP_FWHM,
                bias_paths=bias, dark_paths=dark, flat_paths=flat,
                precomputed_fwhm_stars=pre, shared_reference=(det_target, ref_shape),
                progress_cb=(lambda m, _f=filt: progress_cb(f"{_f}: {m}")) if progress_cb else None,
                cancel_cb=cancel_cb,
            )
            star_stacks[chan] = data if scale <= 1 else stacker._downsample_mean(data, scale)
            used[filt] = info.get("n_frames", len(paths))

    # Under a shared reference stack() skips its per-filter coverage crop, so
    # every channel is on the identical grid. Trimming to a common size from the
    # corner would silently mis-align them if that ever stopped being true.
    shapes = {v.shape for v in list(stacks.values()) + list(star_stacks.values())}
    if len(shapes) != 1:
        raise ValueError(f"channels are on different grids: {shapes} — "
                         "they cannot be combined without re-registration")
    h, w = shapes.pop()
    m = int(EDGE_CROP * min(h, w))
    if m > 0:
        stacks = {k: v[m:-m, m:-m] for k, v in stacks.items()}
        star_stacks = {k: v[m:-m, m:-m] for k, v in star_stacks.items()}

    if cache_dir is not None:
        for c, v in stacks.items():
            try:
                np.save(channel_cache_path(cache_dir, dso_dir.name, tag, c),
                        v.astype(np.float32))
            except Exception:
                _logger.warning("could not cache channel %s", c, exc_info=True)
        for c, v in star_stacks.items():
            try:
                np.save(channel_cache_path(cache_dir, dso_dir.name, tag, f"STARS_{c}"),
                        v.astype(np.float32))
            except Exception:
                _logger.warning("could not cache star channel %s", c, exc_info=True)

    rgb = compose(stacks, **compose_kw)
    star_info = None
    if len(star_stacks) == 3:
        rgb, star_info = apply_rgb_stars(rgb, stacks, star_stacks, compose_kw)
        if progress_cb:
            progress_cb(f"stars from RGB: {star_info['stars']} stars, "
                        f"{100 * star_info['coverage']:.2f}% of the field recoloured")
    info = {
        "stars": star_info,
        "recipe": recipe,
        "flats": use_flats,
        "channels": {c: resolved[c] for c in resolved},
        "frames": used,
        "reference": ref_path.name,
        "shape": rgb.shape[:2],
    }

    if products_dir is not None:
        try:
            from astropy.io import fits as _fits
            ref_header = _fits.getheader(ref_path)
        except Exception:
            ref_header = None
            _logger.warning("could not read reference header for WCS", exc_info=True)
        try:
            info["fits"] = save_channel_fits(
                stacks, products_dir, dso_dir.name, tag, info,
                ref_header=ref_header, crop_margin=m, scale=scale)
            info["channel_jpgs"] = save_channel_jpgs(
                stacks, products_dir, dso_dir.name, tag,
                **{k: v for k, v in compose_kw.items() if k != "scnr"})
            if progress_cb:
                progress_cb(f"wrote {len(info['fits'])} channel FITS + "
                            f"{len(info['channel_jpgs'])} channel JPEGs")
        except Exception:
            # The colour image is the deliverable; losing the per-channel
            # exports must not lose a 20-minute stack.
            _logger.exception("channel product export failed")

    return rgb, info


@lru_cache(maxsize=8)
def _label_font(size: int):
    """A TrueType font at *size*, or PIL's bitmap default if none can be loaded.

    PIL's default font is a ~11px bitmap that does not scale, which is why the
    sweep labels were unreadable on a 760px panel. matplotlib is already a
    dependency and ships DejaVuSans, so it is the one scalable font this machine
    is guaranteed to have; the rest are fallbacks, and the bitmap default is the
    last resort so a missing font can never cost someone their sweep sheet.
    """
    from PIL import ImageFont

    candidates = []
    try:
        from matplotlib import font_manager
        candidates.append(font_manager.findfont("DejaVu Sans"))
    except Exception:
        _logger.debug("matplotlib font lookup failed", exc_info=True)
    candidates += ["DejaVuSans.ttf", "arial.ttf", "segoeui.ttf"]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    _logger.warning("no scalable font found — sweep labels will be tiny")
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10.1
    except TypeError:
        return ImageFont.load_default()


def _wrap_tokens(draw, tokens: list[str], font, avail: float) -> tuple[list[str], bool]:
    """Greedily pack *tokens* into lines no wider than *avail*.

    Returns (lines, fits) — *fits* is False when some single token is wider than
    *avail* even alone, which is the caller's signal to try a smaller font.
    """
    lines: list[str] = []
    current = ""
    fits = True
    for token in tokens:
        trial = f"{current}  {token}" if current else token
        if current and draw.textlength(trial, font=font) > avail:
            lines.append(current)
            current = token
        else:
            current = trial
        if draw.textlength(current, font=font) > avail:
            fits = False
    if current:
        lines.append(current)
    return lines, fits


def _draw_panel_label(draw, width: int, panel_id: int, label: str) -> None:
    """Stamp *panel_id* and its settings across the top of one sweep panel.

    The id is drawn far larger than the settings on purpose: it is the one thing
    a human reads off the sheet — pick a panel, then type its number back — and
    it has to survive being viewed on a phone.

    The settings wrap onto extra lines rather than shrinking without limit. A
    narrow panel (a tall target thumbnailed to well under 760px) or a sweep over
    more keys than the usual three would otherwise drive the font down until the
    text was both unreadable AND clipped at the panel edge — which is the bug
    this label was rewritten to fix, so it is worth keeping wrapped.
    """
    pad = max(6, width // 90)
    id_font = _label_font(max(34, width // 13))
    id_text = f"#{panel_id}"
    id_box = draw.textbbox((0, 0), id_text, font=id_font)
    id_h = id_box[3] - id_box[1]

    text_x = pad + (id_box[2] - id_box[0]) + 2 * pad
    avail = max(1, width - text_x - pad)
    tokens = [t for t in label.split("  ") if t]

    size = max(22, width // 26)
    while True:
        font = _label_font(size)
        lines, fits = _wrap_tokens(draw, tokens, font, avail)
        if fits or size <= 10:
            break
        size -= 2

    line_h = draw.textbbox((0, 0), "Ag", font=font)[3] if lines else 0
    text_h = line_h * len(lines)
    bar_h = max(id_h, text_h) + 2 * pad

    draw.rectangle([0, 0, width, bar_h], fill=(0, 0, 0))
    draw.text((pad, (bar_h - id_h) // 2 - id_box[1]), id_text,
              font=id_font, fill=(255, 214, 0))
    y = (bar_h - text_h) // 2
    for line in lines:
        draw.text((text_x, y), line, font=font, fill=(255, 255, 255))
        y += line_h


def sweep(channels: dict, grid: dict, bin_factor: int = 4,
          progress_cb=None) -> tuple[np.ndarray, list[dict]]:
    """Render every combination in *grid* and tile them into one labelled sheet.

    grid maps a compose() keyword to a list of values; the product is rendered.
    Channels are binned first — the point is comparing the look, not the pixels,
    and binning keeps a nine-panel sweep to a few seconds instead of minutes.

    Returns (sheet, combos) where combos[i] is the settings for panel i, so the
    caller can tell the user which `reuse` invocation reproduces each one.
    """
    import itertools
    from PIL import Image, ImageDraw
    from stacking import stacker

    binned = {k: (v if bin_factor <= 1 else
                  v[:v.shape[0] // bin_factor * bin_factor,
                    :v.shape[1] // bin_factor * bin_factor]
                  .reshape(v.shape[0] // bin_factor, bin_factor,
                           v.shape[1] // bin_factor, bin_factor).mean((1, 3)))
              for k, v in channels.items()}

    keys = sorted(grid)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*(grid[k] for k in keys))]
    panels = []
    for i, combo in enumerate(combos, 1):
        if progress_cb:
            progress_cb(f"sweep {i}/{len(combos)}: "
                        + "  ".join(f"{k}={v}" for k, v in combo.items()))
        rgb = compose(binned, **combo)
        img = Image.fromarray(stacker.sky_parity((np.clip(rgb, 0, 1) * 255).astype(np.uint8)))
        img.thumbnail((760, 760))
        d = ImageDraw.Draw(img)
        label = "  ".join(f"{k.replace('_pct','').replace('softening','soft')}={v}"
                          for k, v in combo.items())
        # i is 1-based and matches the numbering the chat listing prints, so the
        # number on the panel is the number the user quotes back.
        _draw_panel_label(d, img.width, i, label)
        panels.append(np.asarray(img))

    cols = min(3, len(panels))
    rows = (len(panels) + cols - 1) // cols
    ph, pw = max(p.shape[0] for p in panels), max(p.shape[1] for p in panels)
    sheet = np.zeros((rows * (ph + 4), cols * (pw + 4), 3), np.uint8)
    for i, pnl in enumerate(panels):
        r, c = divmod(i, cols)
        sheet[r*(ph+4):r*(ph+4)+pnl.shape[0], c*(pw+4):c*(pw+4)+pnl.shape[1]] = pnl
    return sheet, combos


def save_channel_jpgs(channels: dict[str, np.ndarray], out_dir: Path, dso: str,
                      tag: str, black_pct: float = BLACK_PCT,
                      white_pct: float = WHITE_PCT,
                      subtract_background: bool = SUBTRACT_BACKGROUND,
                      softening: float = SOFTENING,
                      mesh: int = BG_MESH_FRACTION,
                      max_px: int = CHANNEL_JPG_MAX_PX,
                      ha_gain: float = HA_GAIN,
                      white_balance: str = WHITE_BALANCE,
                      deblur: int = DEBLUR_ITERS,
                      dering: str = DEBLUR_DERING,
                      method: str = DEBLUR_METHOD,
                      palette_gain=PALETTE_GAIN) -> list[Path]:
    """Write one mono JPEG per channel, on the composite's shared scale.

    Deliberately not per-channel autostretch: these are meant to explain the
    colour image, so a channel that is genuinely faint has to *look* faint here.
    Stretched with the same black/white/softening the composite used, so each
    one is literally that channel's plane before SCNR and the L substitution.

    Downscaled to preview size by default. At full resolution these are ~41 MB
    each — 164 MB of mono JPEG per render, more than the colour image itself —
    to answer a question ("what is this channel contributing?") that a screen
    cannot ask at full resolution anyway. The FITS is the archival copy.
    """
    from PIL import Image
    from stacking import stacker
    channels = _deblurred(channels, deblur, dering, method)
    subbed, white = _prepare(channels, subtract_background, mesh, white_pct, ha_gain,
                             white_balance, palette_gain=palette_gain, chroma_match="L" in channels)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    # For HALRGB, R and L here are the BLENDED planes (what the composite
    # used), HA is the raw subtracted Ha stack and HA_EXCESS the emission map
    # that was added — the three together explain where the red came from.
    for chan in ("R", "G", "B", "L", "HA", "HA_EXCESS"):
        if chan not in subbed:
            continue
        mono = _stretch(subbed[chan], black_pct, white, softening)
        arr = stacker.sky_parity((np.clip(np.nan_to_num(mono), 0.0, 1.0) * 255).astype(np.uint8))
        img = Image.fromarray(arr, mode="L")
        if max_px and max(img.size) > max_px:
            ratio = max_px / max(img.size)
            img = img.resize((max(1, int(img.width * ratio)),
                              max(1, int(img.height * ratio))), Image.LANCZOS)
        path = out_dir / f"process_{dso}_{tag}_{chan}.jpg"
        img.save(path, quality=92, optimize=True)
        written.append(path)
    return written


def save_channel_fits(channels: dict[str, np.ndarray], out_dir: Path, dso: str,
                      tag: str, info: dict, ref_header=None,
                      crop_margin: int = 0, scale: int = 1) -> list[Path]:
    """Write each stacked channel as a linear float32 FITS.

    This is the scientific product: calibrated, registered, sigma-clip combined
    ADU with the sky level restored — the thing worth handing to PixInsight or
    re-measuring later. The JPEGs are a rendering of it and throw most of it
    away.

    IMAGETYP is 'STACK', never 'LIGHT'. Nothing here can be collected as data
    anyway (every light-gathering path requires a LIGHT parent directory, and
    these land under Iris/<dso>/), but a stack that announces itself as a light
    frame is an accident waiting for the one path that forgets to check.
    """
    from astropy.io import fits

    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for chan, data in channels.items():
        hdu = fits.PrimaryHDU(np.asarray(data, dtype=np.float32))
        h = hdu.header
        h["OBJECT"] = (dso, "target")
        h["IMAGETYP"] = ("STACK", "combined result, not a light frame")
        h["FILTER"] = (info.get("channels", {}).get(chan, "?"), "source filter")
        h["CHANNEL"] = (chan, "role in the colour recipe")
        h["RECIPE"] = (info.get("recipe", "?"), "colour recipe")
        h["NFRAMES"] = (int(info.get("frames", {}).get(
            info.get("channels", {}).get(chan, ""), 0)), "frames combined")
        h["FLATCOR"] = (bool(info.get("flats", True)), "flat correction applied")
        h["STACKMTH"] = ("SIGMA_CLIP_FWHM", "combine method")
        h["REFFRAME"] = (str(info.get("reference", "?"))[:68], "registration reference")
        h["BUNIT"] = ("ADU", "sky level restored after levelling")
        h["DATE"] = (datetime.now(timezone.utc).isoformat(timespec="seconds"), "file written (UTC)")

        # Pointing and optics, always. These are the mount's estimate rather
        # than a solve, so they are not a WCS and must not be dressed up as one
        # — but they are exactly the hint a plate solver wants, which makes the
        # difference between a blind solve and an instant one.
        if ref_header is not None:
            for k in ("OBJCTRA", "OBJCTDEC", "RA", "DEC", "FOCALLEN", "XPIXSZ",
                      "YPIXSZ", "INSTRUME", "TELESCOP", "SITELAT", "SITELONG"):
                if k in ref_header:
                    h[k] = ref_header[k]

        # Carry the reference frame's plate solution, but only when it is still
        # true of these pixels. The edge crop shifts the reference pixel, and
        # binning changes the plate scale — a silently wrong WCS is worse than
        # none, so anything unusual means we simply omit it.
        if ref_header is not None and scale <= 1:
            wcs_keys = ("CTYPE1", "CTYPE2", "CRVAL1", "CRVAL2", "CRPIX1", "CRPIX2",
                        "CD1_1", "CD1_2", "CD2_1", "CD2_2", "CDELT1", "CDELT2",
                        "CROTA2", "EQUINOX", "RADESYS")
            if all(k in ref_header for k in ("CRPIX1", "CRPIX2", "CRVAL1", "CRVAL2")):
                for k in wcs_keys:
                    if k in ref_header:
                        h[k] = ref_header[k]
                h["CRPIX1"] = float(ref_header["CRPIX1"]) - crop_margin
                h["CRPIX2"] = float(ref_header["CRPIX2"]) - crop_margin
                h["HISTORY"] = f"WCS from {info.get('reference','?')}, CRPIX-{crop_margin}"
        elif ref_header is not None:
            h["HISTORY"] = f"WCS omitted: output binned {scale}x"

        path = out_dir / f"process_{dso}_{tag}_{chan}.fits"
        hdu.writeto(path, overwrite=True)
        written.append(path)
    return written


RENDER_LOG_NAME = "process_log.json"
RENDER_LOG_MAX = 200


def latest_sweep(out_dir: Path) -> Optional[dict]:
    """The most recent sweep entry from the render log, or None.

    Read back rather than re-derived from AUTO_SWEEP on purpose: a sweep that
    pinned an axis (`auto black=55`) does not use the standard grid, and the
    grid itself may change. The numbers printed on the sheet only mean anything
    against the list that sheet was built from.
    """
    import json
    path = out_dir / RENDER_LOG_NAME
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(entries, dict):
        entries = entries.get("entries", [])
    sweeps = [e for e in entries
              if isinstance(e, dict) and e.get("kind") == "sweep" and e.get("variants")]
    if not sweeps:
        return None
    return max(sweeps, key=lambda e: str(e.get("time", "")))


def record_render(out_dir: Path, entry: dict,
                  max_entries: int = RENDER_LOG_MAX) -> Optional[Path]:
    """Append one render to Iris/<dso>/process_log.json.

    Output filenames are keyed on dso + recipe + flat state only, so every
    re-render at a different stretch overwrites the last one. Without a record,
    a picture on disk cannot tell you what made it — and since the interesting
    parameters are exactly the ones that leave no trace (black, white, soft,
    mesh, scnr), that is the difference between an experiment and a guess.

    Read-append-atomic-replace. Two renders finishing in the same instant on the
    same target could lose one entry; that is worth accepting to avoid a lock
    file in a directory the user browses. Never raises — a lost log entry must
    not fail a render.
    """
    import json
    import os
    path = out_dir / RENDER_LOG_NAME
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, list):
                existing = []
        except FileNotFoundError:
            existing = []
        except ValueError:
            # Truncated by a crash mid-write, say. Keep it rather than silently
            # dropping the render history on the floor.
            existing = []
            try:
                path.replace(path.with_suffix(".json.bad"))
                _logger.warning("unreadable %s kept as %s.bad", path.name, path.name)
            except OSError:
                pass
        existing.append(entry)
        if len(existing) > max_entries:
            existing = existing[-max_entries:]
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, path)
        return path
    except Exception:
        _logger.warning("could not write %s", path, exc_info=True)
        return None


def sweep_link(out_dir: Path, tag: str, opts: dict) -> Optional[dict]:
    """Which panel of the latest sweep these display options are, if any.

    -> {"from_sweep": {"time", "file"}, "panel": n} or None. A render picked
    off a sweep sheet is the owner's choice between alternatives, which is
    exactly the label an automatic stretch is scored against
    (docs/AUTO_STRETCH_PLAN.md). Before this, the link existed only as
    timestamp order in the log.
    """
    entry = latest_sweep(out_dir)
    if entry is None or (entry.get("tag") or entry.get("recipe")) != tag:
        return None

    def same(a, b):
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(a)))
        return str(a).lower() == str(b).lower()

    for i, combo in enumerate(entry.get("variants") or [], 1):
        if combo and all(k in opts and same(v, opts[k]) for k, v in combo.items()):
            return {"from_sweep": {"time": entry.get("time"), "file": entry.get("file")},
                    "panel": i}
    return None


def mark_kept(out_dir: Path, recipe: Optional[str] = None) -> Optional[dict]:
    """Stamp the latest render or publish (of *recipe*, if given) as the keeper.

    -> the marked entry, or None if there is none. `keep` is the owner saying
    "this one": the cleanest stretch label there is. Same read-modify-atomic-
    replace as record_render.
    """
    import json
    import os
    path = out_dir / RENDER_LOG_NAME
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entries, list):
        return None
    want = recipe.upper() if recipe else None
    for e in reversed(entries):
        if not isinstance(e, dict) or e.get("kind") not in ("render", "publish"):
            continue
        if want and want not in (str(e.get("recipe") or "").upper(),
                                 str(e.get("tag") or "").upper()):
            continue
        from datetime import datetime
        e["kept"] = datetime.now().astimezone().isoformat(timespec="seconds")
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entries, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, path)
        return e
    return None


def save_sheet(sheet: np.ndarray, path: Path) -> Path:
    """Write a contact sheet as-is.

    Not save_rgb: that flips vertically for the FITS origin convention, which
    would turn the panel labels upside down — the sheet is already in display
    orientation because its panels were flipped individually.
    """
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(sheet.astype(np.uint8)).save(path, quality=92, optimize=True)
    return path


def save_rgb(rgb: np.ndarray, path: Path, max_px: Optional[int] = None) -> Path:
    """Write an RGB float image (0..1) as a JPEG with no text or furniture.

    Oriented by stacker.sky_parity(): the same row order as every other
    picture product, so a colour render and its channel JPEGs match.
    """
    from PIL import Image
    from stacking import stacker
    img = Image.fromarray(stacker.sky_parity((np.clip(rgb, 0, 1) * 255).astype(np.uint8)))
    if max_px and max(img.size) > max_px:
        ratio = max_px / max(img.size)
        img = img.resize((max(1, int(img.width * ratio)),
                          max(1, int(img.height * ratio))), Image.LANCZOS)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Full chroma (4:4:4) at quality 95, not the JPEG default of 4:2:0 at 92.
    # Found 2026-09-25 on a denoised NGC 7380: smooth colour gradients with
    # no grain to hide behind quantise into an 8 px lattice (16 px in the
    # subsampled chroma), visible at high zoom and absent from a lossless
    # save. Raw composites hide the same blocks under their noise. The cost
    # is ~1.6x the file size; a denoised deliverable is the wrong place to
    # save it.
    img.save(path, quality=95, subsampling=0, optimize=True)
    return path
