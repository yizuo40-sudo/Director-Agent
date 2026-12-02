"""Check the host-required white-gutter grid, not facial identity or artistry."""
from io import BytesIO
from PIL import Image, ImageStat

CHECK_VERSION = 'white-grid-and-empty-cells-v2'


def inspect_sheet(data):
    with Image.open(BytesIO(data)) as source:
        image = source.convert('L')
    width,height=image.size
    if min(width,height)<300:
        return {'ok':False,'reason':'角色图尺寸不足以核验九宫格','empty_cells':[]}
    scores=[]
    for row in range(3):
        for col in range(3):
            # Stay away from gutters and row boundaries. A genuinely empty
            # studio cell has almost no tonal variation in its interior.
            cell=image.crop((int((col+.22)*width/3),int((row+.30)*height/3),
                             int((col+.78)*width/3),int((row+.85)*height/3)))
            scores.append(round(ImageStat.Stat(cell).stddev[0],3))
    empty=[i+1 for i,value in enumerate(scores) if value<10]
    pixels=image.load()
    # Our prompt requires thin white gutters. Verify two horizontal separators
    # and two vertical separators IN EACH ROW so a merged bottom row cannot pass.
    xs=range(int(width*.03),int(width*.97),3)
    horizontal=[]
    for fraction in (1/3,2/3):
        score,y=max((sum(pixels[x,y]>230 for x in xs)/len(xs),y)
                    for y in range(int(height*(fraction-.085)),int(height*(fraction+.085))))
        horizontal.append((round(score,3),y))
    boundaries=[0,horizontal[0][1],horizontal[1][1],height]
    vertical=[]
    for row in range(3):
        start,end=boundaries[row:row+2]
        ys=range(int(start+(end-start)*.2),int(start+(end-start)*.8),3)
        vertical.append([round(max(sum(pixels[x,y]>230 for y in ys)/len(ys)
            for x in range(int(width*(fraction-.04)),int(width*(fraction+.04)))),3)
            for fraction in (1/3,2/3)])
    grid_ok=all(score>=.85 for score,_ in horizontal) and all(score>=.85 for row in vertical for score in row)
    return {'ok':not empty and grid_ok,'empty_cells':empty,'cell_contrast':scores,
            'grid_ok':grid_ok,'horizontal_gutters':horizontal,'vertical_gutters':vertical,
            'check':CHECK_VERSION,'scope':'只核验规定的白色分隔线及明显空格，不代替人物身份目视验收'}
