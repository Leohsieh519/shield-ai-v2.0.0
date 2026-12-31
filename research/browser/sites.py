"""實驗用的網頁清單（#707 的後續研究）。"""

SITES = {
    "cwa": ("氣象署縣市預報", "https://www.cwa.gov.tw/V8/C/W/County/County.html?CID=66"),
    "pchome": ("PChome 24h 首頁", "https://24h.pchome.com.tw/"),
    "youtube": ("YouTube 影片頁", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    "twse": ("證交所首頁", "https://www.twse.com.tw/zh/index.html"),
    "wiki": ("維基百科長文", "https://zh.wikipedia.org/wiki/%E8%87%BA%E7%81%A3"),
    "mops": ("公開資訊觀測站", "https://mops.twse.com.tw/mops/#/web/home"),
    "tpex": ("櫃買中心首頁", "https://www.tpex.org.tw/zh-tw/index.html"),
    "datagov": ("政府資料開放平臺", "https://data.gov.tw/datasets/search"),
    "youbike": ("YouBike 站點", "https://www.youbike.com.tw/region/main/stations/"),
    "momo": ("momo 購物首頁", "https://www.momoshop.com.tw/main/Main.jsp"),
    "104": ("104 找工作", "https://www.104.com.tw/jobs/search/?keyword=python"),
    "hahow": ("Hahow 課程列表", "https://hahow.in/courses"),
    "threads": ("Threads 個人頁", "https://www.threads.com/@zuck"),
    "vocus": ("方格子首頁", "https://vocus.cc/"),
    "cdc": ("疾管署首頁", "https://www.cdc.gov.tw/"),
    "tra": ("台鐵首頁", "https://www.railway.gov.tw/tra-tip-web/tip"),
}

# 寫原型時沒有看過、也沒有針對它們修過的網站，用來估計真正的相容程度
UNSEEN = {
    "lottery": ("台灣彩券", "https://www.taiwanlottery.com/"),
    "airtw": ("環境部空氣品質", "https://airtw.moenv.gov.tw/"),
    "taipower": (
        "台電今日電力資訊",
        "https://www.taipower.com.tw/d006/loadGraph/loadGraph/load_briefing3.html",
    ),
    "cpc": ("中油首頁", "https://www.cpc.com.tw/"),
    "591": ("591 租屋列表", "https://rent.591.com.tw/list?region=1"),
    "accupass": ("Accupass 活動", "https://www.accupass.com/"),
    "thsrc": ("高鐵首頁", "https://www.thsrc.com.tw/"),
    "shopee": ("蝦皮首頁", "https://shopee.tw/"),
    "icook": ("愛料理首頁", "https://icook.tw/"),
    "post": ("中華郵政首頁", "https://www.post.gov.tw/post/index.jsp"),
}
SITES |= UNSEEN
