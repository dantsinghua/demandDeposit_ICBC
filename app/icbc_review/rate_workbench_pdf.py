"""Bounded out-of-process PDFium text and page geometry reader. No JavaScript runtime."""
import ctypes as c
import base64
import json
import math
from pathlib import Path
import sys


def read(library,path):
    pdf=c.CDLL(library)
    ptr,integer,double,flt=c.c_void_p,c.c_int,c.c_double,c.c_float
    def fn(name, result, *args):
        handle=getattr(pdf,name)
        handle.restype=result
        handle.argtypes=list(args)
        return handle
    initialize=fn('FPDF_InitLibrary',None)
    destroy=fn('FPDF_DestroyLibrary',None)
    open_pdf=fn('FPDF_LoadMemDocument',ptr,ptr,integer,c.c_char_p)
    close_pdf=fn('FPDF_CloseDocument',None,ptr)
    page_count=fn('FPDF_GetPageCount',integer,ptr)
    get_page=fn('FPDF_LoadPage',ptr,ptr,integer)
    close_page=fn('FPDF_ClosePage',None,ptr)
    width=fn('FPDF_GetPageWidth',double,ptr)
    height=fn('FPDF_GetPageHeight',double,ptr)
    num_objects=fn('FPDFPage_CountObjects',integer,ptr)
    obj_at=fn('FPDFPage_GetObject',ptr,ptr,integer)
    obj_type=fn('FPDFPageObj_GetType',integer,ptr)
    bounds=fn('FPDFPageObj_GetBounds',integer,ptr,*([c.POINTER(flt)]*4))
    form_count=fn('FPDFFormObj_CountObjects',integer,ptr)
    form_at=fn('FPDFFormObj_GetObject',ptr,ptr,integer)
    image_size=(fn('FPDFImageObj_GetImagePixelSize',integer,ptr,c.POINTER(c.c_uint),c.POINTER(c.c_uint))
                if hasattr(pdf,'FPDFImageObj_GetImagePixelSize') else None)
    get_bitmap=fn('FPDFImageObj_GetBitmap',ptr,ptr)
    bitmap_width=fn('FPDFBitmap_GetWidth',integer,ptr)
    bitmap_height=fn('FPDFBitmap_GetHeight',integer,ptr)
    bitmap_stride=fn('FPDFBitmap_GetStride',integer,ptr)
    bitmap_format=fn('FPDFBitmap_GetFormat',integer,ptr)
    bitmap_buffer=fn('FPDFBitmap_GetBuffer',ptr,ptr)
    close_bitmap=fn('FPDFBitmap_Destroy',None,ptr)
    get_text=fn('FPDFText_LoadPage',ptr,ptr)
    close_text=fn('FPDFText_ClosePage',None,ptr)
    num_chars=fn('FPDFText_CountChars',integer,ptr)
    get_char=fn('FPDFText_GetUnicode',c.c_uint,ptr,integer)
    charbox=fn('FPDFText_GetCharBox',integer,ptr,integer,*([c.POINTER(double)]*4))
    origin=fn('FPDFText_GetCharOrigin',integer,ptr,integer,c.POINTER(double),c.POINTER(double))
    text_obj=fn('FPDFText_GetTextObject',ptr,ptr,integer) if hasattr(pdf,'FPDFText_GetTextObject') else None
    render=fn('FPDFTextObj_GetTextRenderMode',integer,ptr) if text_obj else None
    legacy_mode=fn('FPDFText_GetTextRenderMode',integer,ptr,integer) if hasattr(pdf,'FPDFText_GetTextRenderMode') else None
    fill=fn('FPDFText_GetFillColor',integer,ptr,integer,*([c.POINTER(c.c_uint)]*4)) if hasattr(pdf,'FPDFText_GetFillColor') else None
    data=Path(path).read_bytes()
    if not 0<len(data)<=16*1024*1024:raise ValueError('FILE_SIZE')
    buffer=c.create_string_buffer(data)
    initialize()
    doc=open_pdf(buffer,len(data),None)
    if not doc:raise ValueError('PDF_UNREADABLE')
    pages=[]
    total_chars=0
    total_objects=0
    total_previews=0
    def small_preview(handle):
        nonlocal total_previews
        iw,ih=c.c_uint(),c.c_uint()
        if (not image_size or not image_size(handle,c.byref(iw),c.byref(ih))
                or not 0<iw.value*ih.value<=2_000_000 or total_previews>=64):
            return None
        total_previews+=1
        bitmap=get_bitmap(handle)
        if not bitmap:return None
        try:
            sw,sh=bitmap_width(bitmap),bitmap_height(bitmap)
            stride,mode=bitmap_stride(bitmap),bitmap_format(bitmap)
            channels={1:1,2:3,3:4,4:4}.get(mode)
            buf=bitmap_buffer(bitmap)
            if not channels or not buf or sw!=iw.value or sh!=ih.value or not sw*channels<=stride<=sw*channels+16:
                return None
            # Keep all source pixels for small marks. Larger originals go to
            # optical review if a high-resolution sample cannot certify them.
            if max(sw,sh)>256:
                return None
            rgb=bytearray()
            for row in range(sh):
                data=c.string_at(buf+row*stride,sw*channels)
                for i in range(0,len(data),channels):
                    if mode==1:
                        rgb.extend((data[i],)*3)
                    else:
                        b,g,r=data[i:i+3]
                        if mode==4:
                            a=data[i+3]
                            r,g,b=(255-(255-v)*a//255 for v in (r,g,b))
                        rgb.extend((r,g,b))
            return (sw,sh,base64.b64encode(rgb).decode('ascii'))
        finally:
            close_bitmap(bitmap)
    try:
        count=page_count(doc)
        if not 0<count<=200:raise ValueError('PAGE_COUNT')
        for index in range(count):
            page=get_page(doc,index)
            if not page:raise ValueError('PAGE')
            text=None
            try:
                w,h=width(page),height(page)
                if not all(math.isfinite(v) and 0<v<=100000 for v in (w,h)):raise ValueError('GEOMETRY')
                coverage=0
                unread_image=False
                small_images=[]
                def image_fraction(handle,depth=0):
                    nonlocal total_objects,unread_image
                    total_objects+=1
                    if total_objects>100000 or depth>8:raise ValueError('OBJECT_COUNT')
                    typ=obj_type(handle)
                    if typ not in (3,5):return 0
                    coords=[flt() for _ in range(4)]
                    area=0
                    if bounds(handle,*[c.byref(v) for v in coords]):
                        left,bottom,right,top=(v.value for v in coords)
                        area=max(0,min(w,right)-max(0,left))*max(0,min(h,top)-max(0,bottom))/(w*h)
                    if typ==3:
                        if not unread_image:
                            preview=small_preview(handle) if 0<area<=.04 and not depth else None
                            if preview:
                                small_images.append(preview)
                            else:
                                unread_image=True
                                small_images.clear()
                        return area
                    children=form_count(handle)
                    if children<0 or children>20000:raise ValueError('FORM_SIZE')
                    # Form-local child bounds may use a different transform; the
                    # displayed form's own extent is an upper bound on its raster.
                    return min(area,sum(image_fraction(form_at(handle,j),depth+1) for j in range(children)))
                for j in range(num_objects(page)):
                    coverage+=image_fraction(obj_at(page,j))
                text=get_text(page)
                if not text:raise ValueError('TEXT')
                n=num_chars(text)
                total_chars+=n
                if n<0 or total_chars>700000:raise ValueError('TEXT_SIZE')
                lines=[]
                chars=[]
                rect=None
                prior=None
                def flush():
                    nonlocal chars,rect
                    s=''.join(chars).strip()
                    if s and rect:lines.append([s,*[round(v,3) for v in rect]])
                    chars=[];rect=None
                for j in range(n):
                    cp=get_char(text,j)
                    if cp in (10,13):flush();prior=None;continue
                    if not 32<=cp<=0x10ffff or 0xd800<=cp<=0xdfff:continue
                    obj=text_obj(text,j) if text_obj else None
                    mode=render(obj) if obj else (legacy_mode(text,j) if legacy_mode else -1)
                    if mode in (3,7):continue
                    if fill and mode in (0,4):
                        color=[c.c_uint() for _ in range(4)]
                        if fill(text,j,*[c.byref(v) for v in color]) and not color[3].value:continue
                    box=[double() for _ in range(4)]
                    if not charbox(text,j,*[c.byref(v) for v in box]):continue
                    x,right,bottom,top=(v.value for v in box)
                    if not all(map(math.isfinite,(x,right,bottom,top))):continue
                    if right<0 or x>w or top<0 or bottom>h:continue
                    y,b=h-top,h-bottom
                    ox,oy=double(),double()
                    baseline=h-oy.value if origin(text,j,c.byref(ox),c.byref(oy)) else b
                    if prior and (abs(baseline-prior[1])>max(3,(b-y)*0.55) or x<prior[0]-3 or x-prior[2]>max(8,(b-y)*1.25)):
                        flush()
                    chars.append(chr(cp))
                    rect=[x,y,right,b] if rect is None else [min(x,rect[0]),min(y,rect[1]),max(right,rect[2]),max(b,rect[3])]
                    prior=x,baseline,right
                flush()
                pages.append(dict(width=w,height=h,raster=min(1,coverage),lines=lines,
                                  unreadImage=unread_image,smallImages=small_images))
            finally:
                if text:close_text(text)
                close_page(page)
    finally:
        close_pdf(doc);destroy()
    return pages


if __name__=='__main__':
    try:
        sys.stdout.buffer.write(json.dumps(read(sys.argv[1],sys.argv[2]),ensure_ascii=True,separators=(',',':')).encode())
    except Exception:
        sys.exit(2)
