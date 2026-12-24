"""The color scale of the legacy LabVIEW camera picture, for display only.

LabVIEW draws its intensity graphs with three colors and blends linearly between
them: blue at the minimum, lime green halfway, red at the maximum. The values
were read pixel by pixel from screenshots of the LabVIEW front panel (2026-12-09
and 2026-12-24). As in LabVIEW, counts below the minimum stay blue and counts
above the maximum stay red.

This only colors the picture on the screen. It never touches the camera counts.
"""

from matplotlib.colors import LinearSegmentedColormap

# (red, green, blue), 0-255, at the minimum, the middle and the maximum.
LABVIEW_LOW_RGB = (0, 65, 220)
LABVIEW_MIDDLE_RGB = (100, 255, 0)
LABVIEW_HIGH_RGB = (255, 0, 0)

LABVIEW_COLORMAP = LinearSegmentedColormap.from_list(
    "labview",
    [tuple(channel / 255 for channel in rgb)
     for rgb in (LABVIEW_LOW_RGB, LABVIEW_MIDDLE_RGB, LABVIEW_HIGH_RGB)],
)
