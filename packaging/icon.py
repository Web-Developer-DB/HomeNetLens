"""Generate icons for both packages from the logo already used in the network map."""
from pathlib import Path
from PIL import Image, ImageDraw

folder = Path(__file__).parent
icon = Image.new('RGBA', (256, 256))
draw = ImageDraw.Draw(icon)
draw.rounded_rectangle((4, 4, 252, 252), radius=60, fill='#08776b')
draw.line([(40, 128), (86, 128), (106, 77), (141, 181), (161, 128), (216, 128)],
          fill='white', width=12, joint='curve')
icon.save(folder / 'homenetlens.png')
icon.save(folder / 'homenetlens.ico', sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
