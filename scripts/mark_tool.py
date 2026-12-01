# -*- coding: utf-8 -*-
"""漫画汉化 · 标框工具
在图片上框选(或涂抹)每个需要翻译的文字区域,保存坐标供后续翻译、嵌字。

用法:
    python mark_tool.py <图片文件夹> [regions.json]

操作:
    框选模式: 按住左键拖出矩形
    涂抹模式: 按住左键自由涂抹,松开后自动取涂抹范围的包围框
    右键点击已画框 = 删除该框
    [竖排/横排] 决定新框的文字方向
    [保存] 把当前页框保存到 regions.json
    翻页 / 撤销 / 清空 见按钮
"""
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from PIL import Image, ImageDraw, ImageTk
import json, os, sys, shutil, subprocess, threading
import styles

# 项目根目录(本文件所在 manga_tool 的上一级),所有路径从这里推导,避免写死个人目录
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

class MarkTool:
    def __init__(self, root, src_dir, regions_file):
        self.root = root
        try:
            root.protocol('WM_DELETE_WINDOW', lambda: (self._shutdown_job(), root.destroy()))
        except Exception:
            pass
        self.src_dir = src_dir
        self.regions_file = regions_file
        self.data_dir = os.path.dirname(os.path.abspath(regions_file))
        self.pages = self._list_pages(src_dir)
        if not self.pages:
            messagebox.showerror("错误", f"图片文件夹里没有图片: {src_dir}")
            sys.exit(1)
        self.idx = 0
        self.regions = self._load(regions_file)
        self._snapshot()
        self.mode = tk.StringVar(value="box")     # 前置:框选 / 涂抹
        self.kind = tk.StringVar(value="body")    # 类型:正文 / 无框正文·拟声词 / 标题
        self.cover = tk.StringVar(value="cover")  # 原文处理:overlay直盖 / erase抹除 / cover色块覆盖
        self.gpu = tk.BooleanVar(value=self._cfg_lama(regions_file))  # 「抹除」时是否用 GPU(LaMa)
        self.dir_mode = tk.StringVar(value="auto")  # 方向:自动检测 / 横排 / 竖排
        self.vertical = tk.BooleanVar(value=True)  # 兼容旧代码(非 auto 时同步)
        self.size = tk.StringVar(value="20")       # 字号(新框默认)
        self.align_mode = tk.StringVar(value="自动")   # 标题对齐:自动/靠左/居中/靠右
        self.erase = tk.BooleanVar(value=True)     # 兼容旧代码(=cover=='erase')
        self.sfx = tk.BooleanVar(value=False)      # 兼容旧代码(=kind=='plain')
        # 可视化文字样式:正文 / 拟声 / 标题 三组
        self.body_style_id = tk.StringVar(value=styles.DEFAULT_BODY)
        self.sfx_style_id = tk.StringVar(value=styles.DEFAULT_SFX)
        self.title_style_id = tk.StringVar(value=styles.DEFAULT_TITLE)
        self._style_btns = {'body': {}, 'sfx': {}, 'title': {}}
        # 每组的字体(空=默认字体),可同步预览
        self.body_font = tk.StringVar(value='')
        self.sfx_font = tk.StringVar(value='')
        self.title_font = tk.StringVar(value='')
        self._font_combo = {}
        # 软件内记忆:每种类型各自记住「原文处理」和「GPU」选择
        _ui0 = _load_ui_cfg()
        self._cover_mem = dict({'body': 'cover', 'plain': 'overlay', 'title': 'cover'},
                               **(_ui0.get('coverMem') or {}))
        self._gpu_mem = dict({'body': False, 'plain': False, 'title': False},
                             **(_ui0.get('gpuMem') or {}))
        # 记忆使用:勾选后,切换类型再切回来保留该类型上次的选择
        self.remember = tk.BooleanVar(value=bool(_ui0.get('rememberErase', True)))
        self._cover_default = {'body': 'cover', 'plain': 'overlay', 'title': 'cover'}
        self._undo_stack = []
        self._sel = None          # 当前选中的框下标(点选框后可实时改设置)
        self._syncing = False     # 防止设置变量联动时递归
        self.auto_size = tk.BooleanVar(value=True)    # 嵌字时自动检测原文字号
        self.auto_dir = tk.BooleanVar(value=True)     # 嵌字时自动检测横竖
        _fs0 = self._cfg_val(regions_file, 'follow_style', True)
        self.follow_style = tk.BooleanVar(value=(_fs0 is not False))  # 嵌字时跟随原文样式(字色/描边/空心/字距)
        self.use_lama = tk.BooleanVar(value=self._cfg_lama(regions_file))  # 嵌字时用 GPU(LaMa)去字
        self.lang = tk.StringVar(value=self._cfg_val(regions_file, 'lang', 'ja'))  # 原文语言 ja/ko
        self.scope = tk.StringVar(value="page")   # 处理范围:page=当前页 / book=整本
        self.detect_mode = tk.StringVar(value='all')   # 自动标框:all=全部(自动区分) / bubble=只标气泡 / sfx=只标拟声词
        self.proof_mode = tk.StringVar(value="原文+译文")   # 校对模式:原文+译文 / 只校原文
        self.trans_cfg = _load_trans_cfg()             # 翻译设置:引擎列表 + 代理
        self.page_boxes = []       # 当前页已画的框(原始坐标)
        self.cur_key = None        # 当前页的 key(无扩展名),用于正确归属
        self._drag = None          # (x0,y0,x1,y1) 显示坐标
        self._paint_pts = []       # 涂抹模式的点(显示坐标)
        self._scale = 1.0
        self._img = None           # 当前页原始 PIL
        self._tkimg = None
        self.ocr_file = os.path.join(os.path.dirname(regions_file), 'ocr_text.json')
        self.box_text = self._load(self.ocr_file)   # 每框识别/识读的原文
        self._snapshot()
        self.trans_file = os.path.join(os.path.dirname(regions_file), 'trans.json')
        self.trans = self._load(self.trans_file)    # 每框译文
        self._snapshot()

        # 打开时优先跳到第一个有标框的页(封面等无框页直接跳过)
        for i, pg in enumerate(self.pages):
            if self.regions.get(os.path.splitext(pg)[0]):
                self.idx = i
                break

        self._build_ui()
        self._load_page()
        pass
        self.root.after(80, self.refresh)   # 窗口真正显示后再适配一次尺寸
        self.root.after(500, lambda: first_run_help_gate(self.root))

    # ---------- 基础 ----------
    @staticmethod
    def _list_pages(d):
        exts = ('.webp', '.png', '.jpg', '.jpeg', '.bmp')
        return sorted(f for f in os.listdir(d) if f.lower().endswith(exts))

    @staticmethod
    def _load(path):
        if os.path.exists(path):
            try:
                return json.load(open(path, encoding='utf-8'))
            except Exception:
                return {}
        return {}

    @staticmethod
    def _cfg_lama(regions_file):
        try:
            cfg_path = os.path.join(os.path.dirname(regions_file), 'config.json')
            return bool(json.load(open(cfg_path, encoding='utf-8')).get('lama', False))
        except Exception:
            return False

    @staticmethod
    def _cfg_val(regions_file, key, default):
        try:
            cfg_path = os.path.join(os.path.dirname(regions_file), 'config.json')
            return json.load(open(cfg_path, encoding='utf-8')).get(key, default)
        except Exception:
            return default

    def _snapshot(self):
        """记下当前内存数据的快照,保存时用来判断"哪些页是本端改过的"。"""
        try:
            self._base_regions = json.loads(json.dumps(self.regions))
        except Exception:
            self._base_regions = {}
        try:
            self._base_text = json.loads(json.dumps(getattr(self, 'box_text', {})))
        except Exception:
            self._base_text = {}
        try:
            self._base_trans = json.loads(json.dumps(getattr(self, 'trans', {})))
        except Exception:
            self._base_trans = {}

    def _merge_save(self, path, mem, base):
        """按页合并:本端改过的页用内存版,其它页以磁盘为准。

        双端同时编辑同一本时,不会因为本端保存把另一端的删除/新增覆盖掉。
        """
        disk = {}
        if os.path.exists(path):
            try:
                disk = json.load(open(path, encoding='utf-8'))
            except Exception:
                disk = {}
        out = dict(disk)
        for k in set(list(mem.keys()) + list(base.keys())):
            if mem.get(k) != base.get(k):
                out[k] = mem.get(k, [])
        return out

    def _write_sync_base(self):
        """框数/文本对齐时记录配对基线,供「同步」按坐标找回配对。"""
        try:
            reg = self._load(self.regions_file)
            ocr = self._load(self.ocr_file)
            tr = self._load(self.trans_file)
            nb = {}
            for pg, arr in reg.items():
                o = ocr.get(pg) or []
                t2 = tr.get(pg) or []
                if len(o) != len(arr) or len(t2) != len(arr):
                    continue
                nb[pg] = [{'x': b.get('x'), 'y': b.get('y'), 'w': b.get('w'), 'h': b.get('h'),
                           'ocr': o[k], 'trans': t2[k]} for k, b in enumerate(arr)]
            with open(os.path.join(self.data_dir, '_sync_base.json'), 'w', encoding='utf-8') as f:
                json.dump(nb, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def _save(self):
        # 提交当前页(用 cur_key,无扩展名)
        if self.cur_key:
            self.regions[self.cur_key] = list(self.page_boxes)
        # 按页合并:只覆盖本端改过的页,其它页保留磁盘上的(可能是网页端刚改的)
        merged = self._merge_save(self.regions_file, self.regions,
                                  getattr(self, '_base_regions', self.regions))
        with open(self.regions_file, 'w', encoding='utf-8') as f:
            json.dump(merged, f, ensure_ascii=False, indent=1)
        self._write_sync_base()
        self.regions = merged
        # 顺便记录设置(GPU去字开关)
        try:
            cfg_path = os.path.join(os.path.dirname(self.regions_file), 'config.json')
            _has_gpu = any(styles.gpu_of(x) for arr in self.regions.values() for x in arr)
            json.dump({'lama': bool(_has_gpu), 'lang': self.lang.get(),
                       'auto_size': bool(self.auto_size.get()),
                       'auto_dir': (self.dir_mode.get() == 'auto'),
                       'follow_style': bool(self.follow_style.get())},
                      open(cfg_path, 'w', encoding='utf-8'))
        except Exception:
            pass

    def _write_follow_style(self):
        """立即把「样式自动识别」写进 config.json(嵌字时脚本读取 follow_style)。"""
        try:
            cfg_path = os.path.join(os.path.dirname(self.regions_file), 'config.json')
            try:
                cfg = json.load(open(cfg_path, encoding='utf-8'))
            except Exception:
                cfg = {}
            cfg['follow_style'] = bool(self.follow_style.get())
            json.dump(cfg, open(cfg_path, 'w', encoding='utf-8'), ensure_ascii=False)
            self.status.config(text='样式自动识别(跟随原文样式):' +
                                    ('开' if self.follow_style.get() else '关') + ' —— 重新嵌字生效')
        except Exception as e:
            self.status.config(text='写入样式开关失败:%s' % e)

    def _page_key(self):
        return os.path.splitext(self.pages[self.idx])[0]

    def _size_val(self):
        try:
            return max(8, int(float(str(self.size.get()).strip())))
        except Exception:
            return 20

    # ---------- UI ----------
    def _toggle_row2(self):
        """收起/展开第二行处理按钮:展开时箭头朝右 ▸,收起时箭头朝下 ▾。"""
        try:
            if getattr(self, '_row2_open', True):
                self._row2_wrap.pack_forget()
                self._row2_btn.config(text="▾")
                self._row2_open = False
            else:
                try:
                    self._row2_wrap.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(1, 0), before=self._row2_next)
                except Exception:
                    self._row2_wrap.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(1, 0))
                self._row2_btn.config(text="▸")
                self._row2_open = True
        except Exception:
            pass

    def _build_ui(self):
        def _sep(parent):
            tk.Label(parent, text='│', fg='#b8b8b8').pack(side=tk.LEFT, padx=6)

        # 第一行:导航 + 操作
        top = tk.Frame(self.root)
        top.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(4, 1))
        self._row2_btn = tk.Button(top, text="▸", width=2, relief=tk.FLAT,
                                   font=("Microsoft YaHei", 9),
                                   command=self._toggle_row2)
        self._row2_btn.pack(side=tk.LEFT, padx=(0, 2))
        _first = tk.Button(top, text="◀", width=3, command=self.prev_page)
        _first.pack(side=tk.LEFT)
        self._row1_first = _first
        self.jump_var = tk.StringVar()
        jump = tk.Entry(top, textvariable=self.jump_var, width=5, justify='center')
        jump.pack(side=tk.LEFT, padx=2)
        jump.bind('<Return>', lambda e: self.jump_page())
        tk.Button(top, text="跳", width=3, command=self.jump_page).pack(side=tk.LEFT, padx=(0, 2))
        tk.Button(top, text="▶", width=3, command=self.next_page).pack(side=tk.LEFT)
        tk.Label(top, text="页").pack(side=tk.LEFT, padx=(2, 4))
        tk.Button(top, text="刷新", command=self.refresh).pack(side=tk.LEFT, padx=(0, 2))
        _sep(top)
        tk.Button(top, text="撤销", command=self.undo).pack(side=tk.LEFT, padx=4)
        tk.Button(top, text="保存", command=self.save_btn).pack(side=tk.LEFT, padx=4)
        tk.Button(top, text="清空本页", command=self.clear_page).pack(side=tk.LEFT, padx=4)
        _sep(top)
        tk.Label(top, text="范围(OCR/标框/翻译/全自动):").pack(side=tk.LEFT, padx=(0, 0))
        tk.Radiobutton(top, text="当前页", variable=self.scope, value="page").pack(side=tk.LEFT)
        tk.Radiobutton(top, text="整本", variable=self.scope, value="book").pack(side=tk.LEFT)
        tk.Button(top, text="取消当前任务", command=self.cancel_job).pack(side=tk.RIGHT, padx=(6, 4))
        # 第二行:按「标注 → 识别 → 翻译 → 批量 → 嵌字」分组排布(行首小箭头可收起/展开)
        row2wrap = tk.Frame(self.root)
        row2wrap.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(1, 0))
        top1b = tk.Frame(row2wrap)
        top1b.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._row2_frame = top1b
        self._row2_wrap = row2wrap
        self._row2_open = True
        # ① 标注
        tk.Button(top1b, text="自动标框", command=self.auto_detect).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(top1b, textvariable=self.detect_mode, width=11, state='readonly',
                     values=['全部(自动区分)', '只标气泡', '只标拟声词']).pack(side=tk.LEFT, padx=(0, 2))
        _sep(top1b)
        # ② 识别 / 查看
        tk.Button(top1b, text="OCR识别", command=self.run_ocr).pack(side=tk.LEFT, padx=(0, 4))
        tk.Button(top1b, text="单页识图", command=lambda: self.vision_page(False)).pack(side=tk.LEFT, padx=4)
        tk.Button(top1b, text="拟声填词", command=lambda: self.vision_page(True)).pack(side=tk.LEFT, padx=4)
        _sep(top1b)
        # ③ 翻译 / 校对
        tk.Button(top1b, text="翻译", command=self.translate_text).pack(side=tk.LEFT, padx=(0, 4))
        self.force_trans = tk.BooleanVar(value=bool(self.trans_cfg.get('overwrite', True)))  # 强制重译(与翻译设置同一开关)
        _cb_force = tk.Checkbutton(top1b, text="强制重译", variable=self.force_trans,
                                   command=self._toggle_force_trans)
        _cb_force.pack(side=tk.LEFT, padx=(0, 8))
        try:
            _cb_force.configure(fg='#b45309')
        except Exception:
            pass
        tk.Button(top1b, text="校对", command=self.proofread_pre).pack(side=tk.LEFT, padx=4)
        ttk.Combobox(top1b, textvariable=self.proof_mode, values=["原文+译文", "只校原文"],
                     width=9, state='readonly').pack(side=tk.LEFT, padx=(0, 2))
        _sep(top1b)
        # ④ 批量流程
        tk.Button(top1b, text="一键识别", command=self.one_click).pack(side=tk.LEFT, padx=(0, 4))
        tk.Button(top1b, text="全自动", command=self.auto_all).pack(side=tk.LEFT, padx=4)
        tk.Button(top1b, text="同步", command=self.sync_pairs).pack(side=tk.LEFT, padx=4)
        _sep(top1b)
        # ⑤ 嵌字
        tk.Button(top1b, text="本机嵌字", command=self.confirm_embed_local).pack(side=tk.LEFT, padx=(0, 4))
        tk.Button(top1b, text="网页嵌字", command=self.confirm_embed_via_web).pack(side=tk.LEFT, padx=4)
        _amb = tk.Menubutton(top1b, text="auto▾", relief=tk.RAISED)
        _am = tk.Menu(_amb, tearoff=0)
        _am.add_command(label="本页 auto → 参与", command=lambda: self.mark_auto('page'))
        _am.add_command(label="仅补有译文的 auto", command=lambda: self.mark_auto('withtrans'))
        _am.add_command(label="全书 auto → 参与", command=lambda: self.mark_auto('book'))
        _am.add_command(label="恢复 auto 标记(不参与)", command=lambda: self.mark_auto('restore'))
        _amb.config(menu=_am)
        _amb.pack(side=tk.LEFT, padx=(4, 0))
        # ⑥ 更多（固定最右）
        _mb = tk.Menubutton(top1b, text="更多 ▾", relief=tk.RAISED)
        _menu = tk.Menu(_mb, tearoff=0)
        _menu.add_command(label="翻译设置", command=self.translate_settings)
        _menu.add_command(label="设置", command=lambda: _show_settings(self.root, self.src_dir))
        _menu.add_command(label="帮助", command=self.show_help)
        _mb.config(menu=_menu)
        _mb.pack(side=tk.RIGHT, padx=(6, 0))

        
        # 底部常驻状态栏:页码/文件名/框数 + 当前任务进度(始终可见)
        bottom = tk.Frame(self.root)
        bottom.pack(side=tk.BOTTOM, fill=tk.X)
        self.pageinfo = tk.Label(bottom, text="", anchor="w", fg="#666")
        self.pageinfo.pack(side=tk.LEFT, padx=6, pady=(0, 2))
        self.status = tk.Label(bottom, text="", anchor="e", fg="#333")
        self.status.pack(side=tk.RIGHT, padx=6, pady=(0, 2))

        # 第二行:标注设置
        top2 = tk.Frame(self.root)
        top2.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(0, 4))
        self._row2_next = top2   # 展开时插回它前面,保持行序
        tk.Label(top2, text="模式:", fg='#2a5d8f').pack(side=tk.LEFT)
        tk.Radiobutton(top2, text="框选(B)", variable=self.mode, value="box").pack(side=tk.LEFT)
        tk.Radiobutton(top2, text="自由框选(P)", variable=self.mode, value="paint").pack(side=tk.LEFT, padx=(0, 10))

        tk.Label(top2, text="类型:", fg='#2a5d8f').pack(side=tk.LEFT)
        for _v, _t in (('body', '正文'), ('plain', '无框正文/拟声词'), ('title', '标题')):
            tk.Radiobutton(top2, text=_t, variable=self.kind, value=_v,
                           command=self._on_kind_change).pack(side=tk.LEFT)
        self._cover_frame = tk.Frame(top2)
        self._cover_frame.pack(side=tk.LEFT, padx=(6, 10))
        self._on_kind_change()

        # 第三行(标注设置续):字号/方向/样式/语言 (避免一行过宽被裁)
        top2b = tk.Frame(self.root)
        top2b.pack(side=tk.TOP, fill=tk.X, padx=4, pady=(0, 4))
        tk.Label(top2b, text="字号:", fg='#2a5d8f').pack(side=tk.LEFT)
        ttk.Combobox(top2b, textvariable=self.size, values=[str(i) for i in range(10, 81, 10)],
                     width=4).pack(side=tk.LEFT)
        tk.Checkbutton(top2b, text="自动字号", variable=self.auto_size).pack(side=tk.LEFT, padx=(2, 10))
        tk.Label(top2b, text="方向:", fg='#2a5d8f').pack(side=tk.LEFT)
        for _v, _t in (('auto', '自动检测'), ('v', '竖排'), ('h', '横排')):
            tk.Radiobutton(top2b, text=_t, variable=self.dir_mode, value=_v).pack(side=tk.LEFT)
        tk.Label(top2b, text="对齐:", fg='#2a5d8f').pack(side=tk.LEFT, padx=(8, 0))
        self._align_combo = ttk.Combobox(top2b, textvariable=self.align_mode, width=6,
                                         state='readonly', values=['自动', '靠左', '居中', '靠右'])
        self._align_combo.pack(side=tk.LEFT)
        self._align_combo.bind('<<ComboboxSelected>>', self._align_done)
        self._align_hint = tk.Label(top2b, text='', fg='#888', font=('Microsoft YaHei', 8))
        self._align_hint.pack(side=tk.LEFT, padx=(4, 0))
        self._style_btn = tk.Button(top2b, text="样式 ▸", width=7, command=self._toggle_style_bar)
        self._style_btn.pack(side=tk.LEFT, padx=(6, 0))
        tk.Checkbutton(top2b, text="跟随样式", variable=self.follow_style,
                       command=self._write_follow_style
                       ).pack(side=tk.LEFT, padx=(6, 0))
        tk.Label(top2b, text="语言:").pack(side=tk.LEFT, padx=(10, 0))
        tk.Radiobutton(top2b, text="日", variable=self.lang, value="ja").pack(side=tk.LEFT)
        tk.Radiobutton(top2b, text="韩", variable=self.lang, value="ko").pack(side=tk.LEFT)
        tk.Radiobutton(top2b, text="英", variable=self.lang, value="en").pack(side=tk.LEFT)

        # 可视化样式库(一行小图:直接看到渲染效果)
        self._style_box = tk.Frame(self.root)
        self._style_box.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(2, 0))
        style_bar = self._style_box
        self._build_style_group(style_bar, 'body', '正文')
        self._build_style_group(style_bar, 'sfx', '拟声')
        self._build_style_group(style_bar, 'title', '标题')
        _btnrow = tk.Frame(style_bar)
        _btnrow.pack(side=tk.TOP, fill=tk.X, pady=(2, 0))
        tk.Button(_btnrow, text='应用到本页', width=9, command=self.apply_style_page
                  ).pack(side=tk.LEFT, padx=(4, 0))
        tk.Button(_btnrow, text='应用到全部', width=9, command=self.apply_style_all
                  ).pack(side=tk.LEFT, padx=(2, 0))
        self._style_visible = False   # 默认收起文字样式栏
        try:
            self._style_box.pack_forget()
        except Exception:
            pass
        self._refresh_style_buttons()

        # 选中框时:改工具栏设置 → 立即写回该框
        for _v in (self.kind, self.cover, self.dir_mode, self.size):
            try:
                _v.trace_add('write', lambda *a: self._apply_current_to_sel())
            except Exception:
                pass
        try:
            self.gpu.trace_add('write', lambda *a: self._apply_current_to_sel())
            self.gpu.trace_add('write', self._remember_gpu)
        except Exception:
            pass
        try:
            self.auto_size.trace_add('write', lambda *a: self._apply_current_to_sel())
        except Exception:
            pass

        self._hint_label = tk.Label(self.root, text="单击框 = 编辑属性(选中后改设置实时写回) · 双击框 = 编辑文字(原文/译文) · 左键拖框/自由框选 · 右键删框 · 1/2/3=类型 · E=原文处理 · G=GPU · T=翻译 · O=识别 · F5 刷新",
                 fg="#888", anchor="w")
        self._hint_label.pack(side=tk.TOP, fill=tk.X, padx=6)

        self.canvas = tk.Canvas(self.root, bg="#333", cursor="crosshair")
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<ButtonPress-1>", self.on_down)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_up)
        self.canvas.bind("<Button-3>", self.on_right)
        self.canvas.bind("<Double-Button-1>", self.on_double)
        self.canvas.bind("<Configure>", self._on_configure)
        self.root.bind("<F5>", lambda e: self.refresh())
        # 快捷键
        self.root.bind("<Left>", lambda e: self.prev_page())
        self.root.bind("<Right>", lambda e: self.next_page())
        self.root.bind("<Control-z>", lambda e: self.undo())
        self.root.bind("<Control-s>", lambda e: self.save_btn())
        # 快捷键(焦点在输入框/下拉时自动忽略)
        self.root.bind("b", lambda e: self._key('mode_box'))
        self.root.bind("p", lambda e: self._key('mode_paint'))
        self.root.bind("1", lambda e: self._key('kind_body'))
        self.root.bind("2", lambda e: self._key('kind_plain'))
        self.root.bind("3", lambda e: self._key('kind_title'))
        self.root.bind("e", lambda e: self._key('cover_cycle'))
        self.root.bind("g", lambda e: self._key('gpu_toggle'))
        self.root.bind("t", lambda e: self._key('translate'))
        self.root.bind("o", lambda e: self._key('ocr'))

    # ---------- 页面 ----------
    def _load_page(self):
        self.cur_key = self._page_key()
        self.page_boxes = [_norm_box(b) for b in self.regions.get(self.cur_key, [])]
        self._img = Image.open(os.path.join(self.src_dir, self.pages[self.idx])).convert("RGB")
        self._fit()
        self._redraw()

    def _goto(self, new_idx):
        self._save()          # 先提交旧页(用旧 cur_key)
        self.idx = new_idx
        self._load_page()     # 再载新页

    def _fit(self):
        cw = max(self.canvas.winfo_width(), 300)
        ch = max(self.canvas.winfo_height(), 300)
        w, h = self._img.size
        self._scale = min(cw / w, ch / h)
        disp = self._img.resize((int(w * self._scale), int(h * self._scale)), Image.LANCZOS)
        self._tkimg = ImageTk.PhotoImage(disp)

    def _redraw(self):
        if not self._tkimg:
            # 图片还没生成(首次布局前),尝试补做一次适配,避免标框不显示
            try:
                if self._img is not None:
                    self._fit()
            except Exception:
                pass
            if not self._tkimg:
                return
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, anchor=tk.NW, image=self._tkimg)
        texts = self.box_text.get(self._page_key(), [])
        trans = self.trans.get(self._page_key(), [])
        for idx, b in enumerate(self.page_boxes):
            kind = styles.kind_of(b)
            if kind == 'title':
                box_color, label, bg, lw, dash, tint = "#4da6ff", "◆标题", "#123a5c", 3, None, "#4da6ff"
            elif kind == 'plain':
                box_color, label, bg, lw, dash, tint = "#ff2020", "◈拟声", "#5a1a1a", 3, (7, 4), "#ff2020"
            else:
                box_color, label, bg, lw, dash, tint = "#00e000", "●正文", "#0f3d0f", 3, None, "#00e000"
            if self._sel == idx:
                self._draw_box(b, outline="#ffff00", width=5)
            self._draw_box(b, outline=box_color, width=lw, dash=dash, tint=tint)
            # 框外标注:左上=类型(正文/拟声/标题),右上=原文处理(直盖/抹除/覆盖,抹除标注是否 GPU)
            bx0 = b['x'] * self._scale
            by0 = b['y'] * self._scale
            bx1 = (b['x'] + b['w']) * self._scale
            ly = max(1, by0 - 13)          # 放到框上方外侧
            cm = styles.cover_mode(b)
            proc = styles.COVER_LABEL.get(cm, cm)
            if cm == 'erase':
                proc += '·GPU' if styles.gpu_of(b) else '·普通'
            self._label_outside(bx0, ly, label, box_color, 'w', bg)
            self._label_outside(bx1, ly, proc, '#00e5ff' if cm == 'overlay' else
                                ('#ffb020' if cm == 'cover' else '#ff8080'), 'e', '#2a2a2a')
            orig = texts[idx] if idx < len(texts) else ''
            tl = trans[idx] if idx < len(trans) else ''
            x1 = (b['x'] + b['w']) * self._scale
            y0 = b['y'] * self._scale
            if orig:
                short = orig if len(orig) <= 14 else orig[:14] + '…'
                self.canvas.create_text(x1 + 3, y0 - 2, anchor=tk.NW, text=short,
                                        fill="#ff9900", font=("Microsoft YaHei", 9))
            if tl:
                short2 = tl if len(tl) <= 14 else tl[:14] + '…'
                self.canvas.create_text(x1 + 3, y0 + 12, anchor=tk.NW, text='译:' + short2,
                                        fill="#00e5ff", font=("Microsoft YaHei", 9))
        if self._drag:
            self.canvas.create_rectangle(*self._drag, outline="#ffff00", width=2)
        if self._paint_pts:
            for x, y in self._paint_pts:
                r = 4
                self.canvas.create_oval(x-r, y-r, x+r, y+r, fill="#ffff00", outline="")
        n = len(self.page_boxes)
        try:
            setattr(self, '_last_task', '')
            trans = self.trans.get(self._page_key(), [])
            done = sum(1 for x in trans[:n] if str(x).strip())
            self.pageinfo.config(
                text='第 %d/%d 页 · %s · 框 %d · 已译 %d' % (
                    self.idx + 1, len(self.pages), self.pages[self.idx], n, done))
        except Exception:
            pass

    def _label_outside(self, x, y, text, color, anchor, bg):
        """框外侧的小标签(带底色,保证在画面上看得清)。"""
        try:
            _t = self.canvas.create_text(x, y, anchor=(tk.NW if anchor == 'w' else tk.NE),
                                         text=text, fill=color,
                                         font=("Microsoft YaHei", 9, "bold"))
            _bb = self.canvas.bbox(_t)
            if _bb:
                _r = self.canvas.create_rectangle(_bb[0] - 2, _bb[1] - 1, _bb[2] + 2, _bb[3] + 1,
                                                  fill=bg, outline="")
                self.canvas.tag_lower(_r, _t)
        except Exception:
            pass

    def _draw_box(self, b, outline, width=2, dash=None, tint=None):
        x0, y0 = b["x"] * self._scale, b["y"] * self._scale
        x1, y1 = (b["x"] + b["w"]) * self._scale, (b["y"] + b["h"]) * self._scale
        kw = {'outline': outline, 'width': width}
        if dash:
            kw['dash'] = dash
        if tint:
            kw['fill'] = tint
            kw['stipple'] = 'gray12'
        self.canvas.create_rectangle(x0, y0, x1, y1, **kw)

    # ---------- 刷新 ----------
    def refresh(self):
        """重新适配画布尺寸并重画(标框不显示时用)。"""
        try:
            if self._img is not None:
                self._fit()
        except Exception:
            pass
        self._redraw()

    def _on_configure(self, e):
        """画布尺寸变化时重新适配(绑在 canvas 上,布局完成后才会触发)。"""
        if e.widget is not self.canvas:
            return
        size = (e.width, e.height)
        if size == getattr(self, '_last_size', None):
            return
        self._last_size = size
        self.refresh()

    # ---------- 鼠标 ----------
    def on_down(self, e):
        self._down_at = (e.x, e.y)     # 用来区分「点选」还是「拖框」
        if self.mode.get() == "box":
            self._drag = (e.x, e.y, e.x, e.y)
        else:
            self._paint_pts = [(e.x, e.y)]

    def on_drag(self, e):
        if self.mode.get() == "box":
            if self._drag:
                x0, y0, _, _ = self._drag
                self._drag = (x0, y0, e.x, e.y)
        else:
            self._paint_pts.append((e.x, e.y))
        self._redraw()

    def on_up(self, e):
        if getattr(self, '_dbl', False):
            # 双击(改字/选框)时抬手不建框,避免误标新框
            self._drag = None
            self._paint_pts = []
            return
        d0 = getattr(self, '_down_at', None)
        if self.mode.get() == "box":
            if self._drag:
                x0, y0, x1, y1 = self._drag
                self._drag = None
                # 几乎没移动 → 视为「点选」:选中该框,方便改设置
                if abs(x1 - x0) <= 3 and abs(y1 - y0) <= 3:
                    self._select_at(d0[0] if d0 else e.x, d0[1] if d0 else e.y)
                    self._redraw()
                    return
                if abs(x1 - x0) > 3 and abs(y1 - y0) > 3:
                    self._add_box(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        else:
            pts = self._paint_pts
            self._paint_pts = []
            if pts:
                xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
                if (max(xs) - min(xs)) < 4 and (max(ys) - min(ys)) < 4:
                    # 只是点了一下,不建零尺寸框
                    self._redraw()
                    return
                self._push_undo()
                b = self._new_box_fields()
                b.update({
                    "x": round(min(xs) / self._scale),
                    "y": round(min(ys) / self._scale),
                    "w": round((max(xs) - min(xs)) / self._scale),
                    "h": round((max(ys) - min(ys)) / self._scale),
                    # 涂抹模式:存原始笔画点,擦除时用自由形状遮罩
                    "points": [[round(x / self._scale), round(y / self._scale)] for x, y in pts],
                })
                self.page_boxes.append(b)
        self._redraw()

    def on_right(self, e):
        # 删除命中的框
        for i, b in enumerate(self.page_boxes):
            x0, y0 = b["x"] * self._scale, b["y"] * self._scale
            x1, y1 = (b["x"] + b["w"]) * self._scale, (b["y"] + b["h"]) * self._scale
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                self._push_undo()
                self.page_boxes.pop(i)
                # 同步删掉对应原文/译文,避免之后整体错位
                key = self._page_key()
                for d in (self.box_text, self.trans):
                    row = d.get(key)
                    if isinstance(row, list) and i < len(row):
                        row.pop(i)
                self._save_texts()
                break
        self._redraw()

    def _var_for_kind(self, kind):
        if kind == 'title':
            return self.title_style_id
        if kind == 'plain':
            return self.sfx_style_id
        return self.body_style_id

    def _box_style(self):
        """新框样式:按当前类型取对应样式组的选中项。"""
        return self._var_for_kind(self.kind.get()).get() or styles.KIND_DEFAULT_STYLE[self.kind.get()]

    def _on_kind_change(self, *_):
        """切换类型:恢复该类型上次用的「原文处理/GPU」,再刷新界面。"""
        k = self.kind.get()
        self.sfx.set(k == 'plain')
        self._syncing = True
        try:
            if self.remember.get():
                self.cover.set(self._cover_mem.get(k, self._cover_default.get(k, 'cover')))
                self.gpu.set(bool(self._gpu_mem.get(k, False)))
            else:
                self.cover.set(self._cover_default.get(k, 'cover'))
                self.gpu.set(False)
        finally:
            self._syncing = False
        self._rebuild_cover_ui()

    def _rebuild_cover_ui(self):
        """原文处理:译文直盖 / 抹除(*可勾 GPU 去字) / 色块覆盖。"""
        try:
            for w in self._cover_frame.winfo_children():
                w.destroy()
            tk.Label(self._cover_frame, text="原文处理:", fg='#2a5d8f').pack(side=tk.LEFT)
            _plain = (self.kind.get() == 'plain')
            for val, txt in (('overlay', '译文直盖'), ('erase', '抹除'), ('cover', '色块覆盖')):
                rb = tk.Radiobutton(self._cover_frame, text=txt, variable=self.cover, value=val,
                                    command=self._on_cover_change)
                if _plain and val == 'cover':
                    rb.config(state='disabled')   # 拟声词不允许色块覆盖
                rb.pack(side=tk.LEFT)
            self._gpu_chk = tk.Checkbutton(self._cover_frame, text="GPU去字", variable=self.gpu,
                                           command=self._on_cover_change)
            self._rem_chk = tk.Checkbutton(self._cover_frame, text="记忆使用",
                                           variable=self.remember,
                                           command=self._on_remember_toggle)
            self._rem_chk.pack(side=tk.LEFT, padx=(8, 0))
            self._on_cover_change()
        except Exception:
            pass

    def _on_cover_change(self, *_):
        """只有选「抹除」时才显示 GPU 去字;并记住该类型的选择。"""
        k = self.kind.get()
        if self.remember.get():
            self._cover_mem[k] = self.cover.get()
            self._gpu_mem[k] = bool(self.gpu.get())
        # GPU 勾选同步到全局擦除开关,嵌字时真的生效
        try:
            self.use_lama.set(bool(self.gpu.get()))
        except Exception:
            pass
        try:
            _save_ui_cfg({'coverMem': dict(self._cover_mem), 'gpuMem': dict(self._gpu_mem)})
        except Exception:
            pass
        # GPU 勾选框的显隐:仅「抹除」时出现
        try:
            if self.cover.get() == 'erase':
                if not self._gpu_chk.winfo_ismapped():
                    self._gpu_chk.pack(side=tk.LEFT, padx=(2, 0))
            else:
                self._gpu_chk.pack_forget()
        except Exception:
            pass

    def _remember_gpu(self, *_):
        """GPU 勾选变化时,记到当前类型(软件内记忆)。"""
        if getattr(self, '_syncing', False):
            return
        try:
            self._gpu_mem[self.kind.get()] = bool(self.gpu.get())
        except Exception:
            pass

    def _on_remember_toggle(self, *_):
        # 记忆开关:立即持久化;打开时把当前类型的选择也记下来
        k = self.kind.get()
        if self.remember.get():
            self._cover_mem[k] = self.cover.get()
            self._gpu_mem[k] = bool(self.gpu.get())
        try:
            _save_ui_cfg({'rememberErase': bool(self.remember.get()),
                          'coverMem': dict(self._cover_mem),
                          'gpuMem': dict(self._gpu_mem)})
        except Exception:
            pass

    def _cycle_kind(self):
        order = ['body', 'plain', 'title']
        self.kind.set(order[(order.index(self.kind.get()) + 1) % len(order)])
        self._on_kind_change()

    def _toggle_cover(self):
        # 拟声词只允许 直盖↔抹除(与网页端一致)
        if self.kind.get() == 'plain':
            self.cover.set('erase' if self.cover.get() == 'overlay' else 'overlay')
            self._on_cover_change()
            return
        order = ['overlay', 'erase', 'cover']
        cur = self.cover.get()
        self.cover.set(order[(order.index(cur) + 1) % 3] if cur in order else 'overlay')
        self._on_cover_change()

    def _new_box_fields(self):
        """按当前界面设置生成新框的公共字段(类型/覆盖方式/方向/字号/样式)。"""
        kind = self.kind.get()
        dirm = self.dir_mode.get()
        vertical = 'auto' if dirm == 'auto' else (dirm == 'v')
        cover = self.cover.get()
        _sf = self._style_fields(self._box_style())
        self.erase.set(cover == 'erase')
        fields = {
            'kind': kind,
            'cover': cover,
            'vertical': vertical,
            'size': self._size_val(),
            'erase': (cover == 'erase'),
            'sfx': (kind == 'plain'),
            'style': _sf['style'], 'color': _sf['color'], 'outline': _sf['outline'],
        }
        _font = self._font_var(kind).get()
        if _font:
            fields['font'] = _font
        if cover == 'erase':
            fields['gpu'] = bool(self.gpu.get())
        return fields

    def _style_fields(self, sid):
        """样式 id → 同时写入新字段 style 和旧字段(color/outline),保证旧版本也能读。"""
        st = styles.resolve({'style': sid})
        fill = st.get('fill') or (0, 0, 0)
        white = sum(fill) > 384
        return {
            'style': sid,
            'color': 'white' if white else 'black',
            'outline': bool(st.get('stroke')),
        }

    def _select_at(self, ex, ey):
        """按屏幕坐标选中框(再点空白处取消选中)。"""
        hit = None
        for i, b in enumerate(self.page_boxes):
            x0, y0 = b['x'] * self._scale, b['y'] * self._scale
            x1, y1 = (b['x'] + b['w']) * self._scale, (b['y'] + b['h']) * self._scale
            if x0 <= ex <= x1 and y0 <= ey <= y1:
                hit = i
                break
        self._sel = hit
        if hit is not None:
            b = self.page_boxes[hit]
            self._sync_controls_from_box(b)
            self.status.config(text='已选中框 %d(%s · %s),改工具栏设置会立即写回该框'
                               % (hit, styles.KIND_LABEL.get(styles.kind_of(b), ''),
                                  self._cover_text(b)))
        else:
            self.status.config(text='已取消选中')

    def _cover_text(self, b):
        cm = styles.cover_mode(b)
        txt = styles.COVER_LABEL.get(cm, cm)
        if cm == 'erase':
            txt += '·GPU' if styles.gpu_of(b) else '·普通'
        return txt

    def _sync_controls_from_box(self, b):
        """选中框时,把它的设置回填到工具栏(不改数据)。"""
        self._syncing = True
        try:
            self.kind.set(styles.kind_of(b))
            self.sfx.set(styles.kind_of(b) == 'plain')
            self.cover.set(styles.cover_mode(b))
            self.gpu.set(styles.gpu_of(b))
            v = b.get('vertical')
            self.dir_mode.set('auto' if not isinstance(v, bool) else ('v' if v else 'h'))
            if b.get('size'):
                self.size.set(str(b.get('size')))
            sid = b.get('style')
            k = styles.kind_of(b)
            if sid:
                self._var_for_kind(k).set(sid)
                self._refresh_style_buttons()
            fv = b.get('font') or ''
            self._font_var(k).set(fv)
            cmb = self._font_combo.get({'body': 'body', 'plain': 'sfx',
                                        'title': 'title'}.get(k, 'body'))
            if cmb is not None:
                cmb.set(fv or '默认')
            self._on_cover_change()
            _al = str(b.get('align') or 'auto')
            self.align_mode.set({'left': '靠左', 'center': '居中', 'right': '靠右'}.get(_al, '自动'))
            self._align_touched = False
            try:
                if b.get('align_auto') and _al in ('left', 'center', 'right'):
                    self._align_hint.config(text='(自动判定:%s,可改)' % {'left': '左', 'center': '中', 'right': '右'}[_al])
                else:
                    self._align_hint.config(text='')
            except Exception:
                pass
        finally:
            self._syncing = False

    def _align_done(self, _evt=None):
        self._align_touched = True
        """对齐下拉选完后取消文本选中高亮并把焦点交回画布,避免长期蓝色高亮。"""
        try:
            self._align_combo.selection_clear()
            self._align_combo.selection_range(0, 0)
        except Exception:
            pass
        try:
            self.canvas.focus_set()
        except Exception:
            pass
        self._apply_current_to_sel()

    def _apply_current_to_sel(self, *_):
        """把工具栏当前设置写回选中的框(类型/原文处理/GPU/方向/字号/样式)。"""
        if self._syncing or self._sel is None:
            return
        if not (0 <= self._sel < len(self.page_boxes)):
            self._sel = None
            return
        b = self.page_boxes[self._sel]
        self._push_undo()
        kind = self.kind.get()
        cover = self.cover.get()
        dirm = self.dir_mode.get()
        b['kind'] = kind
        b['cover'] = cover
        b['vertical'] = 'auto' if dirm == 'auto' else (dirm == 'v')
        b['size'] = self._size_val()
        if bool(self.auto_size.get()):
            b.pop('size_fixed', None)
        else:
            b['size_fixed'] = True
        if getattr(self, '_align_touched', False):
            _am = self.align_mode.get()
            b['align'] = {'自动': 'auto', '靠左': 'left', '居中': 'center',
                          '靠右': 'right'}.get(_am, 'auto')
            b.pop('align_auto', None)
            self._align_touched = False
        b['erase'] = (cover == 'erase')
        b['sfx'] = (kind == 'plain')
        if cover == 'erase':
            b['gpu'] = bool(self.gpu.get())
        else:
            b.pop('gpu', None)
        b.update(self._style_fields(self._var_for_kind(kind).get()))
        _font = self._font_var(kind).get()
        if _font:
            b['font'] = _font
        else:
            b.pop('font', None)
        self._redraw()
        self.status.config(text='已把当前设置写到框 %d(%s · %s)'
                           % (self._sel, styles.KIND_LABEL.get(kind, ''), self._cover_text(b)))

    def _add_box(self, dx0, dy0, dw, dh):
        self._push_undo()
        b = self._new_box_fields()
        b.update({
            "x": round(dx0 / self._scale),
            "y": round(dy0 / self._scale),
            "w": round(dw / self._scale),
            "h": round(dh / self._scale),
        })
        self.page_boxes.append(b)

    # ---------- 可视化样式库 ----------
    def _build_style_group(self, parent, kind, title):
        row = tk.Frame(parent)
        row.pack(side=tk.TOP, fill=tk.X, pady=(0, 1))
        frame = tk.Frame(row)
        frame.pack(side=tk.LEFT, padx=(0, 10))
        ids = {'body': styles.BODY_IDS, 'sfx': styles.SFX_IDS,
               'title': styles.TITLE_IDS}[kind]
        lbl = tk.Label(frame, text=title, fg='#2a5d8f', width=9, anchor='w',
                       font=('Microsoft YaHei', 8, 'bold'))
        lbl.pack(side=tk.LEFT)
        setattr(self, '_style_lbl_' + kind, lbl)
        for sid in ids:
            photo = _style_preview_photo(sid, font=self._font_var(kind).get())
            btn = tk.Button(frame, image=photo, relief='ridge', bd=1, padx=0, pady=0,
                            cursor='hand2', command=lambda s=sid: self._pick_style(kind, s))
            btn.pack(side=tk.LEFT, padx=1)
            self._style_btns[kind][sid] = btn
        # 字体选择(选择后小图预览立即跟着变)
        combo = ttk.Combobox(frame, values=['默认'] + styles.FONT_NAMES, width=8,
                             state='readonly')
        combo.set(self._font_var(kind).get() or '默认')
        combo.pack(side=tk.LEFT, padx=(3, 0))
        combo.bind('<<ComboboxSelected>>',
                   lambda e, k=kind: self._on_font_change(k))
        self._font_combo[kind] = combo

    def _font_var(self, kind):
        return {'body': self.body_font, 'sfx': self.sfx_font,
                'title': self.title_font}.get(kind, self.body_font)

    def _on_font_change(self, kind):
        """切换某组字体:更新变量 → 刷新该组预览 → 若选中了框则写回该框。"""
        combo = self._font_combo.get(kind)
        val = combo.get() if combo else '默认'
        self._font_var(kind).set('' if val == '默认' else val)
        for sid, btn in self._style_btns.get(kind, {}).items():
            try:
                btn.config(image=_style_preview_photo(sid, font=self._font_var(kind).get()))
            except Exception:
                pass
        if self._sel is not None and 0 <= self._sel < len(self.page_boxes):
            self._apply_current_to_sel()
        self.status.config(text='%s字体:%s(预览已更新)' % (
            {'body': '正文', 'sfx': '拟声', 'title': '标题'}[kind], val))

    def _toggle_style_bar(self):
        """收起/展开文字样式栏(太占位置时收起)。"""
        self._style_visible = not getattr(self, '_style_visible', True)
        try:
            if self._style_visible:
                try:
                    self._style_box.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(2, 0),
                                         before=self._hint_label)
                except Exception:
                    self._style_box.pack(side=tk.TOP, fill=tk.X, padx=6, pady=(2, 0))
            else:
                self._style_box.pack_forget()
        except Exception:
            pass
        try:
            self._style_btn.config(text='样式 ▾' if self._style_visible else '样式 ▸')
        except Exception:
            pass
        self.status.config(text='样式栏已' + ('展开' if self._style_visible else '收起'))

    def _pick_style(self, kind, sid):
        var = self._var_for_kind('plain' if kind == 'sfx' else kind)
        var.set(sid)
        self._refresh_style_buttons()
        if self._sel is not None and 0 <= self._sel < len(self.page_boxes):
            try:
                self.page_boxes[self._sel].update(self._style_fields(sid))
                self._redraw()
            except Exception:
                pass
        p = styles.preset(sid) or {}
        name = {'body': '正文', 'sfx': '拟声', 'title': '标题'}[kind]
        self.status.config(text='已选%s样式:%s(%s)' % (name, p.get('label', sid), p.get('desc', '')))

    def _refresh_style_buttons(self):
        for kind, var, name in (('body', self.body_style_id, '正文'),
                                ('sfx', self.sfx_style_id, '拟声'),
                                ('title', self.title_style_id, '标题')):
            cur = var.get()
            for sid, btn in self._style_btns.get(kind, {}).items():
                on = (sid == cur)
                btn.config(relief='sunken' if on else 'ridge', bd=2 if on else 1)
            lbl = getattr(self, '_style_lbl_' + kind, None)
            if lbl is not None:
                p = styles.preset(cur) or {}
                lbl.config(text='%s:%s' % (name, p.get('label', '') or '—'))

    def apply_style_page(self):
        """把三类样式分别应用到本页对应类型的框。"""
        sids = {'body': self.body_style_id.get(), 'plain': self.sfx_style_id.get(),
                'title': self.title_style_id.get()}
        self._push_undo()
        cnt = {'body': 0, 'plain': 0, 'title': 0}
        fonts = {'body': self.body_font.get(), 'plain': self.sfx_font.get(),
                 'title': self.title_font.get()}
        for b in self.page_boxes:
            k = styles.kind_of(b)
            b.update(self._style_fields(sids[k]))
            if fonts.get(k):
                b['font'] = fonts[k]
            else:
                b.pop('font', None)
            cnt[k] += 1
        self._redraw()
        self.status.config(text='已把样式应用到本页:正文 %d / 无框 %d / 标题 %d(记得保存)'
                           % (cnt['body'], cnt['plain'], cnt['title']))

    def apply_style_all(self):
        """把三类样式应用到全部页的对应类型框(可 Ctrl+Z 撤销)。"""
        sids = {'body': self.body_style_id.get(), 'plain': self.sfx_style_id.get(),
                'title': self.title_style_id.get()}
        self._push_undo()
        if self.cur_key:
            self.regions[self.cur_key] = list(self.page_boxes)
        cnt = {'body': 0, 'plain': 0, 'title': 0}
        pages = 0
        for _pg, arr in self.regions.items():
            hit = False
            fonts = {'body': self.body_font.get(), 'plain': self.sfx_font.get(),
                     'title': self.title_font.get()}
            for b in arr:
                k = styles.kind_of(b)
                b.update(self._style_fields(sids[k]))
                if fonts.get(k):
                    b['font'] = fonts[k]
                else:
                    b.pop('font', None)
                cnt[k] += 1
                hit = True
            if hit:
                pages += 1
        self.page_boxes = [_norm_box(b) for b in self.regions.get(self.cur_key, [])]
        self._redraw()
        self.status.config(text='已把样式应用到全部(%d 页):正文 %d / 无框 %d / 标题 %d,记得保存'
                           % (pages, cnt['body'], cnt['plain'], cnt['title']))

    # ---------- 按钮 ----------
    def confirm_embed_via_web(self):
        """把「确认嵌字」交给网页端:通知 DSH → 关闭桌面端。"""
        info = _dsh_bridge_info()
        if not info:
            messagebox.showwarning('无法交给网页端',
                                   'DSH 未在运行(找不到本机桥)。\n请先启动 DSH,'
                                   '或直接在网页端工作台点「确认嵌字」。')
            return
        if not messagebox.askyesno(
                '确认嵌字(网页端)',
                '将把当前书交给 DSH 网页端:\n%s\n\n网页端会先自动校对,再让你确认嵌字。\n'
                '确认后**关闭本桌面窗口**。继续吗?' % self.src_dir):
            return
        try:
            self._save()
            import urllib.request
            url = 'http://127.0.0.1:%d/open-embed' % info['port']
            body = json.dumps({'folder': self.src_dir}).encode('utf-8')
            req = urllib.request.Request(url, data=body, method='POST', headers={
                'Content-Type': 'application/json', 'x-manga-token': info['token']})
            with urllib.request.urlopen(req, timeout=10) as r:
                j = json.loads(r.read().decode('utf-8', 'replace'))
            if not j.get('ok'):
                raise RuntimeError(j.get('error') or '未知错误')
        except Exception as e:
            messagebox.showerror('交给网页端失败', str(e))
            return
        self.root.after(300, self.root.destroy)

    def jump_page(self):
        """输入页码直达(1 起,超出范围自动夹取)。"""
        raw = (self.jump_var.get() if hasattr(self, 'jump_var') else '').strip()
        if not raw.isdigit():
            self.status.config(text='请输入页码(1~%d)' % len(self.pages))
            return
        n = int(raw)
        n = max(1, min(len(self.pages), n))
        self.idx = n - 1
        self._load_page()
        try:
            self.jump_var.set('')
        except Exception:
            pass

    def prev_page(self):
        if self.idx > 0:
            self._goto(self.idx - 1)

    def next_page(self):
        if self.idx < len(self.pages) - 1:
            self._goto(self.idx + 1)

    def _push_undo(self, limit=60):
        """记录整本快照,供 Ctrl+Z 撤销(新增/删除/应用样式都走这里)。"""
        try:
            if self.cur_key:
                self.regions[self.cur_key] = list(self.page_boxes)
            self._undo_stack.append(json.dumps(self.regions, ensure_ascii=False))
            if len(self._undo_stack) > limit:
                self._undo_stack.pop(0)
        except Exception:
            pass

    def undo(self):
        if self._undo_stack:
            try:
                self.regions = json.loads(self._undo_stack.pop())
            except Exception:
                pass
            self._load_page()
            self.status.config(text='已撤销')
            return
        if self.page_boxes:
            self.page_boxes.pop()
        self._redraw()

    def clear_page(self):
        self._push_undo()
        self.page_boxes = []
        self._redraw()

    def save_btn(self):
        try:
            self._save()
            n = len(self.page_boxes)
            messagebox.showinfo("已保存",
                f"本页 {n} 个框已保存到:\n{self.regions_file}\n\n(翻页时会自动保存,可放心切换页面)")
        except Exception as e:
            messagebox.showerror("保存失败", f"写入文件出错:\n{e}")

    # ---------- 帮助 ----------
    def show_help(self):
        _show_help_window(self.root)

    # ---------- 翻译 ----------
    def translate_settings(self):
        """翻译引擎多选 + 代理设置。"""
        dlg = tk.Toplevel(self.root)
        dlg.title('翻译设置')
        # 高度按内容自适应(AI 配置区加进来后 400 不够,会把「保存/取消」截掉)
        dlg.geometry('780x640')
        try:
            dlg.minsize(680, 560)
        except Exception:
            pass
        dlg.transient(self.root)

        tk.Label(dlg, text='翻译引擎(可多选,并行查询,取最快返回):',
                 anchor='w').pack(fill=tk.X, padx=14, pady=(14, 6))
        eng_vars = {}
        frm = tk.Frame(dlg)
        frm.pack(fill=tk.X, padx=14)
        for key, name in (('dsh', '交给 DSH 会话翻译(推荐/免API费)'),
                          ('ai', '外接 AI 接口(自动,需Key)'),
                          ('google', 'Google 免费'),
                          ('mymemory', 'MyMemory 免费')):
            v = tk.BooleanVar(value=key in self.trans_cfg.get('engines', []))
            eng_vars[key] = v
            tk.Checkbutton(frm, text=name, variable=v).pack(side=tk.LEFT, padx=(0, 12))

        # ---- AI 翻译接口(双端共享: ~/.manga-workflow/trans.json 的 ai 段) ----
        ai = dict(self.trans_cfg.get('ai') or {})
        if not ai.get('baseUrl') or not ai.get('apiKey'):
            # 默认复用已配置的视觉引擎
            try:
                _v = _load_settings()
                ai.setdefault('baseUrl', _v.get('apiBase') or '')
                ai.setdefault('apiKey', _v.get('apiKey') or '')
                ai.setdefault('model', _v.get('model') or '')
            except Exception:
                pass
        af = tk.LabelFrame(dlg, text=' AI 翻译接口(推荐;免费引擎质量差) ')
        af.pack(fill=tk.X, padx=14, pady=(12, 4))
        row1 = tk.Frame(af)
        row1.pack(fill=tk.X, padx=8, pady=(6, 2))
        tk.Label(row1, text='接口地址:', width=9, anchor='w').pack(side=tk.LEFT)
        ai_base = tk.StringVar(value=ai.get('baseUrl', ''))
        tk.Entry(row1, textvariable=ai_base, width=44).pack(side=tk.LEFT)
        tk.Label(row1, text='  模型:', anchor='w').pack(side=tk.LEFT)
        ai_model = tk.StringVar(value=ai.get('model', ''))
        tk.Entry(row1, textvariable=ai_model, width=16).pack(side=tk.LEFT)
        row2 = tk.Frame(af)
        row2.pack(fill=tk.X, padx=8, pady=(2, 6))
        tk.Label(row2, text='API Key:', width=9, anchor='w').pack(side=tk.LEFT)
        ai_key = tk.StringVar(value=ai.get('apiKey', ''))
        tk.Entry(row2, textvariable=ai_key, width=52, show='*').pack(side=tk.LEFT)
        ai_status = tk.Label(af, text='', fg='#555', anchor='w', justify='left')
        ai_status.pack(fill=tk.X, padx=8, pady=(0, 6))

        def test_ai():
            ai_status.config(text='测试中…', fg='#666')
            dlg.update_idletasks()
            ok, msg = _test_ai_text(ai_model.get().strip(), ai_base.get().strip(),
                                    ai_key.get().strip())
            ai_status.config(text=msg, fg='#1a7f37' if ok else '#c0392b')

        tk.Button(row2, text='测试接口', command=test_ai).pack(side=tk.LEFT, padx=(8, 0))

        ov_var = tk.BooleanVar(value=bool(self.trans_cfg.get('overwrite', True)))
        tk.Checkbutton(dlg, text='重新翻译时覆盖已有译文(推荐勾选)',
                       variable=ov_var).pack(anchor='w', padx=14, pady=(6, 0))
        tk.Label(dlg, text='代理(可选;Google 在国内需要先开机场/代理):',
                 anchor='w').pack(fill=tk.X, padx=14, pady=(10, 6))
        proxy_var = tk.StringVar(value=self.trans_cfg.get('proxy', ''))
        tk.Entry(dlg, textvariable=proxy_var, width=60).pack(fill=tk.X, padx=14)

        tip = ('优先级(勾选多个时):\n'
               '  ① 高优先级:交给 DSH 会话翻译 / 外接 AI 接口\n'
               '  ② 低优先级:免费渠道(Google、MyMemory)\n'
               '· 勾了高优先级就用它;免费渠道只在没有高优先级时兜底\n'
               '· 同时勾了 Google + MyMemory:会并行跑两个渠道并写 trans_alt.json 供对比\n'
               '· 「交给 DSH 会话」:DSH 在运行时直接调用 DSH 模型自动翻译(免 API 费);\n'
               '   DSH 未运行时则导出请求文件,你去会话里让 AI 翻译\n'
               '· 这里与网页端「设置 → 文字翻译引擎」是同一份配置(双端共享)')
        tk.Label(dlg, text=tip, fg='#555', justify='left', anchor='w').pack(fill=tk.X, padx=14, pady=(10, 0))

        def ok():
            chosen = [k for k, v in eng_vars.items() if v.get()]
            self.trans_cfg['engines'] = chosen or ['ai']
            self.trans_cfg['proxy'] = proxy_var.get().strip()
            self.trans_cfg['ai'] = {
                'baseUrl': ai_base.get().strip(),
                'model': ai_model.get().strip(),
                'apiKey': ai_key.get().strip(),
            }
            self.trans_cfg['overwrite'] = bool(ov_var.get())
            _save_trans_cfg(self.trans_cfg)
            self.trans_cfg = _load_trans_cfg()
            try:
                self.force_trans.set(bool(self.trans_cfg.get('overwrite', True)))   # 同步工具栏勾选
            except Exception:
                pass
            dlg.destroy()
            self.status.config(text='翻译设置已保存(双端共享)')

        bf = tk.Frame(dlg)
        bf.pack(side=tk.BOTTOM, pady=12)
        tk.Button(bf, text='保存', command=ok, width=10).pack(side=tk.LEFT, padx=8)
        tk.Button(bf, text='取消', command=dlg.destroy, width=10).pack(side=tk.LEFT, padx=8)
        # 按内容自动撑高,保证「保存/取消」永远可见(不同 DPI 下也不会被截)
        try:
            dlg.update_idletasks()
            need_h = dlg.winfo_reqheight() + 20
            dlg.geometry('780x%d' % max(560, min(need_h, 900)))
        except Exception:
            pass

    def translate_text(self):
        """免费在线翻译:按范围翻译 OCR 原文,写入 trans.json。后台线程 + 流式日志。"""
        if self._any_task_running():
            self._job_busy_msg()
            return
        self._save()
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        scope = self.scope.get()
        key = self._page_key()
        engines = self.trans_cfg.get('engines') or ['dsh']
        ai_cfg = (self.trans_cfg.get('ai') or {})
        ai_ready = bool(ai_cfg.get('baseUrl') and ai_cfg.get('apiKey') and ai_cfg.get('model'))
        if not ai_ready:
            # 没配 AI 接口时,看看视觉引擎里有没有可复用的
            try:
                _v = _load_settings()
                ai_ready = bool(_v.get('apiBase') and _v.get('apiKey') and _v.get('model'))
            except Exception:
                ai_ready = False
        # 优先级:DSH/外接API 高;免费低。都勾时:能自动跑 AI 就先跑 AI,否则用 DSH
        if 'dsh' in engines and not (('ai' in engines) and ai_ready):
            # DSH 在运行 → 通过 host 桥直接调用 DSH 模型(全自动,不花 API 费)
            if _dsh_bridge_info():
                scope = self.scope.get()
                only = self._page_key() if scope == 'page' else None
                self._save()
                # 先算好需要翻译的页(有框 + 有原文 + 还没译文)
                try:
                    reg = self._load(self.regions_file)
                    ocr = self._load(self.ocr_file)
                    tr = self._load(self.trans_file)
                except Exception:
                    reg, ocr, tr = {}, {}, {}
                boxed = [p for p in reg if (reg.get(p) or [])]
                _ov = self.trans_cfg.get('overwrite', True)

                def _need(p):
                    n = len(reg.get(p) or [])
                    if not n:
                        return False
                    if not any(str(x).strip() for x in (ocr.get(p) or [])):
                        return False
                    if _ov:
                        return True     # 覆盖模式:所有有原文的页都重译
                    t = tr.get(p)
                    if not isinstance(t, list) or len(t) < n:
                        return True
                    return any(not str(x).strip() for x in t[:n])
                pages = [only] if only else sorted(p for p in boxed if _need(p))
                if not pages:
                    self.status.config(text='DSH 翻译:没有需要翻译的页(共 %d 页有框,均已翻译或无原文)'
                                       % len(boxed))
                    messagebox.showinfo('无需翻译', '共 %d 页有框,但都已翻译(或没有 OCR 原文)。\n'
                                        '其它页目前没有标框,所以没有可翻译内容。' % len(boxed))
                    return
                skipped = len(boxed) - len(pages)
                self.status.config(text='DSH 翻译:本次 %d 页(共 %d 页有框,其余已译/无原文),开始…'
                                   % (len(pages), len(boxed)))

                def worker():
                    total = 0
                    done_pages = 0
                    err = None
                    for i, pg in enumerate(pages, 1):
                        try:
                            self.root.after(0, lambda p=pg, i=i: self.status.config(
                                text='DSH 翻译中(%d/%d 页):%s' % (i, len(pages), p)))
                            total += _dsh_translate_via_bridge(
                                self.src_dir, pg, overwrite=self.trans_cfg.get('overwrite', True))
                            done_pages += 1
                        except Exception as e:
                            err = '第 %s 页失败:%s' % (pg, e)
                            break
                    if err:
                        msg = ''
                    else:
                        msg = ('DSH 翻译完成:本次 %d 页 / %d 条\n(共 %d 页有框,其余无需翻译)'
                               % (done_pages, total, len(boxed)))
                    self.root.after(0, lambda: self._dsh_done(msg, err))
                threading.Thread(target=worker, daemon=True).start()
                return
            self._export_ai_request()
            return
        if 'dsh' in engines:
            engines = [e for e in engines if e != 'dsh']      # 自动优先,去掉 dsh
        if 'ai' in engines and not ai_ready:
            engines = [e for e in engines if e != 'ai']       # 没配接口就跳过 AI
        free = [e for e in engines if e in ('google', 'mymemory')]
        run_engines = (['ai'] if ('ai' in engines and ai_ready) else []) + free
        if not run_engines:
            run_engines = free or ['google', 'mymemory']
        cmd = [vpy, os.path.join(here, 'translate.py'), self.src_dir]
        cmd += ['--engines', ','.join(run_engines), '--from', self.lang.get()]
        if self.trans_cfg.get('overwrite', True):
            cmd += ['--overwrite']
        proxy = (self.trans_cfg.get('proxy') or '').strip()
        if proxy:
            cmd += ['--proxy', proxy]
        if scope == 'page':
            cmd += ['--page', key]
        self._run_job('翻译', cmd, env,
                      on_line=lambda l: self.status.config(text='翻译中: ' + l),
                      on_done=self._trans_done)

    def _trans_done(self, err, code, lines):
        if err:
            self.status.config(text='翻译失败')
            messagebox.showerror('翻译失败', err)
            return
        self.trans = self._load(self.trans_file)
        self._snapshot()
        self.refresh()
        info = lines[-1] if lines else ''
        messagebox.showinfo('翻译完成', info or '翻译完成')

    def _export_ai_request(self):
        """把待翻译的页/框导出为请求文件,交给 DSH 会话里的 AI 处理。"""
        pages = []
        for p, texts in self.box_text.items():
            trans = self.trans.get(p, [])
            need = [i for i in range(len(texts))
                    if str(texts[i]).strip() and not (i < len(trans) and str(trans[i]).strip())]
            if need:
                pages.append({'page': p, 'boxes': need})
        req = {'folder': self.src_dir, 'pages': pages}
        path = os.path.join(self.src_dir, '_ai_translate_request.json')
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(req, f, ensure_ascii=False, indent=1)
        except Exception as e:
            messagebox.showerror('导出失败', str(e))
            return
        messagebox.showinfo(
            '已导出 AI 翻译请求',
            f'请求已写入:\n{path}\n\n'
            f'待翻译页数:{len(pages)}\n\n'
            '请切到 DSH 会话,对 AI 说:\n「处理翻译请求」或「翻译这个文件夹」')

    # ---------- 重标后同步 ----------
    def sync_pairs(self, quiet=False):
        """同步:只把已标注框的「原文 ↔ 译文」按当前框顺序对齐配对。

        quiet=True 时不弹窗(供兜底后自动调用),返回 (页数, 框数, 对齐处数, 被裁条数)。
        

        不重新 OCR、不重新翻译、不改动没标框的页;框数变化时按索引裁剪/补空,
        让 ocr_text.json / trans.json 与 regions.json 的框一一对应(不串行)。
        """
        if any(getattr(self, a, False) for a in
               ('_ocr_running', '_detect_running', '_trans_running')):
            messagebox.showinfo('提示', '正在处理中,请稍候...')
            return
        # 旧配对基线(上次同步/识别时的「框坐标 + 原文 + 译文」)
        base_file = os.path.join(self.data_dir, '_sync_base.json')
        base = self._load(base_file) if os.path.exists(base_file) else {}
        try:
            self._save()
        except Exception:
            pass
        reg = self._load(self.regions_file)
        ocr = self._load(self.ocr_file)
        tr = self._load(self.trans_file)
        pages = 0
        fixed = 0
        trimmed = 0
        kept = 0
        for pg, arr in reg.items():
            n = len(arr or [])
            if not n:
                continue          # 没标框的页不动
            pages += 1
            # 有基线时:按框坐标把旧原文/译文搬回对应框
            old = base.get(pg) if isinstance(base.get(pg), list) else []
            if old and n:
                def best(ob):
                    bx, by = ob.get('x', 0), ob.get('y', 0)
                    bw, bh = ob.get('w', 1) or 1, ob.get('h', 1) or 1
                    cx, cy = bx + bw / 2.0, by + bh / 2.0
                    pick, bestd = None, 1e9
                    for oi, b2 in enumerate(arr):
                        ox, oy = b2.get('x', 0), b2.get('y', 0)
                        ow, oh = b2.get('w', 1) or 1, b2.get('h', 1) or 1
                        ox2, oy2 = ox + ow / 2.0, oy + oh / 2.0
                        d = ((ox2 - cx) ** 2 + (oy2 - cy) ** 2) ** 0.5
                        if d < bestd:
                            bestd, pick = d, oi
                    lim = max(24.0, 0.45 * min(bw, bh))
                    return pick if bestd <= lim else None
                ocr_row = ocr.get(pg) if isinstance(ocr.get(pg), list) else []
                tr_row = tr.get(pg) if isinstance(tr.get(pg), list) else []
                new_ocr, new_tr = [''] * n, [''] * n
                moved = 0
                for k, b in enumerate(arr):
                    oi = best(b)
                    if oi is None:
                        continue
                    if oi < len(ocr_row) and oi < len(old):
                        new_ocr[k] = old[oi].get('ocr') or (ocr_row[oi] if oi < len(ocr_row) else '')
                        new_tr[k] = old[oi].get('trans') or (tr_row[oi] if oi < len(tr_row) else '')
                        moved += 1
                if moved:
                    ocr[pg] = new_ocr
                    tr[pg] = new_tr
                    fixed += 1
                    continue
            for d in (ocr, tr):
                row = d.get(pg)
                if not isinstance(row, list):
                    d[pg] = [''] * n
                    fixed += 1
                    continue
                if len(row) > n:
                    trimmed += len([x for x in row[n:] if str(x).strip()])
                    d[pg] = row[:n]
                    fixed += 1
                elif len(row) < n:
                    d[pg] = row + [''] * (n - len(row))
                    fixed += 1
            kept += n
        if not fixed:
            self.status.config(text='同步完成:配对已一致(共 %d 页 / %d 框),无需修改' % (pages, kept))
            if not quiet:
                messagebox.showinfo('同步完成',
                                    '共 %d 页有标框(%d 个框),原文与译文的配对已经一致,无需修改。'
                                    % (pages, kept))
            return (pages, kept, 0, 0)
        try:
            with open(self.ocr_file, 'w', encoding='utf-8') as f:
                json.dump(ocr, f, ensure_ascii=False, indent=1)
            with open(self.trans_file, 'w', encoding='utf-8') as f:
                json.dump(tr, f, ensure_ascii=False, indent=1)
        except Exception as e:
            messagebox.showerror('同步失败', '写入失败:%s' % e)
            return
        self.box_text = self._load(self.ocr_file)
        self._snapshot()
        self.trans = self._load(self.trans_file)
        # 更新配对基线(下次同步按新坐标匹配)
        try:
            nb = {}
            for pg, arr2 in reg.items():
                o2 = self.box_text.get(pg) or []
                t2 = self.trans.get(pg) or []
                nb[pg] = [{'x': b.get('x'), 'y': b.get('y'), 'w': b.get('w'), 'h': b.get('h'),
                           'ocr': o2[k] if k < len(o2) else '',
                           'trans': t2[k] if k < len(t2) else ''}
                          for k, b in enumerate(arr2 or [])]
            with open(os.path.join(self.data_dir, '_sync_base.json'), 'w', encoding='utf-8') as f:
                json.dump(nb, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        self.refresh()
        msg = ('已同步 %d 页(共 %d 个框)的原文 ↔ 译文配对。\n\n'
               '· 对齐处数:%d\n' % (pages, kept, fixed))
        if trimmed:
            msg += ('· 注意:%d 条超出了当前框数(对应框已被删除),已从文件中裁掉,\n'
                    '  如需保留请先备份 ocr_text.json / trans.json。\n' % trimmed)
        msg += '\n未重新 OCR,未重新翻译。'
        self.status.config(text='同步完成:%d 页 / %d 框,对齐 %d 处' % (pages, kept, fixed))
        if not quiet:
            messagebox.showinfo('同步完成', msg)
        return (pages, kept, fixed, trimmed)

    # ---------- 全自动:OCR → 翻译 → 校对 → 嵌字 ----------
    def auto_all(self):
        """一键跑完整流程(整本/当前页按「范围」),中途出错即停止并提示。"""
        if self._any_task_running():
            self._job_busy_msg()
            return
        self._save()
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        scope = self.scope.get()
        key = self._page_key()
        # 翻译引擎按优先级(与 translate_text 相同规则)
        engines = self.trans_cfg.get('engines') or ['ai']
        ai_cfg = (self.trans_cfg.get('ai') or {})
        ai_ready = bool(ai_cfg.get('baseUrl') and ai_cfg.get('apiKey') and ai_cfg.get('model'))
        if not ai_ready:
            try:
                _v = _load_settings()
                ai_ready = bool(_v.get('apiBase') and _v.get('apiKey') and _v.get('model'))
            except Exception:
                ai_ready = False
        free = [e for e in engines if e in ('google', 'mymemory')]
        run_engines = (['ai'] if (ai_ready and 'ai' in engines) else []) + free
        if 'dsh' in engines and not run_engines:
            self._export_ai_request()
            self.status.config(text='全自动:已导出翻译请求,请在会话里让 AI 翻译后重跑')
            return
        if not run_engines:
            run_engines = ['google', 'mymemory']
        trans_cmd = [vpy, os.path.join(here, 'translate.py'), self.src_dir,
                     '--engines', ','.join(run_engines), '--from', self.lang.get()]
        if self.trans_cfg.get('overwrite', True):
            trans_cmd += ['--overwrite']
        proxy = (self.trans_cfg.get('proxy') or '').strip()
        if proxy:
            trans_cmd += ['--proxy', proxy]
        if scope == 'page':
            trans_cmd += ['--page', key]
        steps = [
            ('OCR', [vpy, os.path.join(here, 'ocr_regions.py'), self.src_dir,
                     '--lang', self.lang.get()] + (['--page', key] if scope == 'page' else [])),
            ('翻译', trans_cmd),
            ('校对', [vpy, os.path.join(here, 'proofread.py'), self.src_dir, '--stage', 'pre',
                      '--mode', 'orig' if self.proof_mode.get() == '只校原文' else 'both']),
        ]
        self._auto_steps = steps
        self._auto_env = env
        self._auto_i = 0
        self.status.config(text='全自动:开始')
        self.root.after(50, self._auto_next)

    def _auto_next(self):
        steps = getattr(self, '_auto_steps', None)
        i = getattr(self, '_auto_i', 0)
        if not steps or i >= len(steps):
            self.status.config(text='全自动:完成')
            try:
                messagebox.showinfo('全自动完成', 'OCR → 翻译 → 校对 → 嵌字 已全部执行完成。\n'
                                    '嵌字结果在书文件夹的 out/ 或 out_lama/ 里。')
            except Exception:
                pass
            return
        name, cmd = steps[i]
        self._auto_i = i + 1

        def done(err, code, lines):
            if err or code not in (0, 1):
                self.status.config(text='全自动:%s 失败' % name)
                messagebox.showerror('全自动失败', '%s 出错:\n%s' % (name, err or '\n'.join(lines[-5:])))
                return
            self.root.after(30, self._auto_next)

        self._run_job('全自动·' + name, cmd, getattr(self, '_auto_env', {}),
                      on_line=lambda l, n=name: self.status.config(text='全自动[%s]: %s' % (n, l)),
                      on_done=done)

    # ---------- 校对(嵌字前) ----------
    def proofread_pre(self):
        """嵌字前校对:后台跑 proofread.py,结果弹窗展示(不再卡界面)。"""
        if self._any_task_running():
            self._job_busy_msg()
            return
        self._save()
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        mode = 'orig' if self.proof_mode.get() == '只校原文' else 'both'
        cmd = [vpy, os.path.join(here, 'proofread.py'), self.src_dir, '--stage', 'pre', '--mode', mode]
        self._run_job('校对', cmd, env,
                      on_line=lambda l: self.status.config(text='校对中: ' + l),
                      on_done=self._proof_done)

    def _dsh_done(self, msg, err):
        if err:
            self.status.config(text='DSH 翻译失败')
            messagebox.showerror('DSH 翻译失败', err + '\n\n(可改用「导出请求交会话翻译」)')
            return
        self.status.config(text=msg)
        try:
            self.trans = self._load(self.trans_file)
            self._load_page()
        except Exception:
            pass
        messagebox.showinfo('DSH 翻译完成', msg + '\n译文已写入 trans.json')

    def _proof_done(self, err, code, lines):
        report = ('\n'.join(lines)).strip()
        # proofread.py 用退出码 1 表示「发现了问题」,不是程序失败;要展示具体问题
        found = (code == 1) and (('"issues"' in report) or ('"stage"' in report))
        if err and not found:
            self.status.config(text='校对失败')
            messagebox.showerror('校对失败', err)
            return
        self.status.config(text='校对发现问题' if found else '校对完成')
        body = report or '(无输出)'
        if found:
            body = '⚠ 校对发现以下问题(按提示修改后重新校对):\n\n' + body
        dlg = tk.Toplevel(self.root)
        dlg.title('校对结果(发现问题)' if found else '嵌字前校对')
        dlg.geometry('820x560')
        dlg.transient(self.root)
        txt = tk.Text(dlg, wrap='word', font=('Microsoft YaHei', 10))
        txt.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        txt.insert('1.0', body)
        txt.config(state='disabled')
        tk.Button(dlg, text='关闭', command=dlg.destroy, width=10).pack(pady=6)

    # ---------- 项目库 / 成品目录 ----------
    def _project_info(self):
        """返回 (数据目录, 成品目录, 书名)。成品目录 = <工作区>/已完成/<书名>。"""
        ws = ''
        try:
            p = os.path.join(os.path.expanduser('~'), '.manga-workflow', 'settings.json')
            if os.path.exists(p):
                ws = (json.load(open(p, encoding='utf-8')) or {}).get('workspaceDir') or ''
        except Exception:
            ws = ''
        data = getattr(self, 'data_dir', None) or os.path.dirname(os.path.abspath(self.regions_file))
        name = os.path.basename(os.path.abspath(self.src_dir.rstrip('\\/')))
        done = os.path.join(ws, '已完成', name) if ws else ''
        return data, done, name

    def _out_dir(self):
        data = getattr(self, 'data_dir', None) or os.path.dirname(os.path.abspath(self.regions_file))
        return os.path.join(data, 'out_lama' if self.use_lama.get() else 'out')

    def _copy_done(self):
        """把成品 PNG 复制到 <工作区>/已完成/<书名>/。"""
        try:
            data, done, name = self._project_info()
            if not done:
                return ''
            src = self._out_dir()
            if not os.path.isdir(src):
                return ''
            os.makedirs(done, exist_ok=True)
            n = 0
            for f in sorted(os.listdir(src)):
                if f.lower().endswith(('.png', '.jpg', '.webp')):
                    shutil.copy2(os.path.join(src, f), os.path.join(done, f))
                    n += 1
            if n:
                self.status.config(text='[成品] %s(共 %d 页)' % (done, n))
            return done if n else ''
        except Exception as e:
            print('[成品] 复制失败:', e)
            return ''

    def mark_auto(self, mode):
        """auto 参与:mode = page(本页全部) / withtrans(仅补有译文的) / book(全书) / restore(恢复标记)。"""
        try:
            self._save()
            n = 0
            keys = [self._page_key()] if mode == 'page' else sorted(self.regions)
            for k in keys:
                row = self.trans.get(k) or []
                for i, b in enumerate(self.regions.get(k) or []):
                    zh = str(row[i] if i < len(row) else '').strip()
                    if mode == 'restore':
                        if not b.get('auto'):
                            b['auto'] = True
                            n += 1
                    elif b.get('auto'):
                        if mode == 'withtrans' and not zh:
                            continue
                        b['auto'] = False
                        n += 1
            self._snapshot()
            self._save()
            self._load_page()
            self.status.config(text='auto 调整完成:%d 个框' % n)
            messagebox.showinfo('auto 参与', '已调整 %d 个框。' % n)
        except Exception as e:
            messagebox.showerror('auto 参与失败', str(e))

    # ---------- 本机确认嵌字(体检 → 校对 → 嵌字) ----------
    def confirm_embed_local(self):
        if self._any_task_running():
            self._job_busy_msg()
            return
        self._save()
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['MANGA_DATA_DIR'] = getattr(self, 'data_dir', self.src_dir)
        out = self._out_dir()
        mode = 'orig' if self.proof_mode.get() == '只校原文' else 'both'
        embed_cmd = [vpy, os.path.join(here, 'embed_regions.py'), self.src_dir,
                     self.regions_file, self.trans_file, out]
        if not self.auto_size.get():
            embed_cmd.append('--no-auto-size')
        if not self.auto_dir.get():
            embed_cmd.append('--no-auto-dir')
        if self.use_lama.get():
            embed_cmd.append('--lama')
        steps = [
            ('体检', [vpy, os.path.join(here, 'preflight.py'), self.src_dir]),
            ('校对', [vpy, os.path.join(here, 'proofread.py'), self.src_dir, '--stage', 'pre', '--mode', mode]),
            ('嵌字', embed_cmd),
        ]
        self._ce_steps = steps
        self._ce_env = env
        self._ce_i = 0
        self.status.config(text='确认嵌字:体检 0%')
        self.root.after(50, self._confirm_next)

    def _confirm_next(self):
        steps = getattr(self, '_ce_steps', None)
        i = getattr(self, '_ce_i', 0)
        if not steps or i >= len(steps):
            self.status.config(text='确认嵌字:完成 100%')
            done = self._copy_done()
            self.trans = self._load(self.trans_file)
            self._load_page()
            msg = '嵌字完成:\n%s' % self._out_dir()
            if done:
                msg += '\n\n成品已复制到:\n%s' % done
            messagebox.showinfo('确认嵌字', msg)
            return
        name, cmd = steps[i]
        self._ce_i = i + 1
        pct0 = {0: 0, 1: 10, 2: 30}.get(i, 30)
        pct1 = {0: 10, 1: 30, 2: 95}.get(i, 95)
        self.status.config(text='确认嵌字[%s]:%d%% 启动...' % (name, pct0))
        lines_seen = {'n': 0}
        total = max(1, len(self.regions))

        def line_cb(l, n=name, a=pct0, z=pct1):
            lines_seen['n'] += 1
            if n == '嵌字':
                pct = min(z, a + int((lines_seen['n'] / float(total)) * (z - a)))
                self.status.config(text='确认嵌字[%s]:%d%% %s' % (n, pct, l[:60]))
            else:
                self.status.config(text='确认嵌字[%s]:%d%% %s' % (n, a, l[:60]))

        def done(err, code, lines):
            # 体检/校对:退出码 1 表示「发现问题」,不算失败
            if err and code not in (0, 1):
                self.status.config(text='确认嵌字:%s 失败' % name)
                messagebox.showerror('确认嵌字失败', '%s 出错:\n%s' % (name, err))
                return
            self.root.after(30, self._confirm_next)

        self._run_job('确认嵌字·' + name, cmd, getattr(self, '_ce_env', {}),
                      on_line=line_cb, on_done=done)

    # ---------- 单页识图翻译 / 拟声识别填词 ----------
    def vision_page(self, sfx=False):
        if self._any_task_running():
            self._job_busy_msg()
            return
        self._save()
        key = self._page_key()
        # 付费入口:先给框数/花费预估,用户确认后才调用视觉引擎
        try:
            _n = len((self.regions.get(key) or []))
        except Exception:
            _n = 0
        _lo = max(0.01, _n * 0.01)
        _hi = max(0.02, _n * 0.02)
        _what = '拟声识别填词' if sfx else '单页识图翻译'
        if not messagebox.askokcancel(
                _what + ' · 费用预估',
                '本页(第 %s 页)有 %d 个框。\n\n'
                '将调用「视觉引擎(付费)」重新识别本页文字,\n'
                '再交给 DSH 翻译(不额外计费)。\n\n'
                '预估花费:¥%.2f ~ ¥%.2f\n\n继续吗?' % (key, _n, _lo, _hi)):
            self.status.config(text='已取消(未调用付费视觉引擎)')
            return
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['MANGA_DATA_DIR'] = getattr(self, 'data_dir', self.src_dir)
        cmd = [vpy, os.path.join(here, 'ocr_fallback.py'), self.src_dir,
               '--mode', 'all', '--force', '--page', key]
        name = '拟声识别填词' if sfx else '单页识图翻译'
        self.status.config(text='%s:识别第 %s 页...' % (name, key))

        def done(err, code, lines):
            if err and code not in (0, 1):
                self.status.config(text='%s 识别失败' % name)
                messagebox.showerror(name + '失败', err)
                return
            self.status.config(text='%s:翻译第 %s 页...' % (name, key))
            try:
                n_done = _dsh_translate_via_bridge(self.src_dir, key, timeout=600, overwrite=True)
            except Exception as e:
                self.status.config(text='%s:DSH 翻译失败' % name)
                messagebox.showerror(name + '失败',
                                     '识别完成,但 DSH 翻译失败:\n%s\n\n请先启动 DSH 并打开本会话后重试。' % e)
                return
            try:
                self.trans = self._load(self.trans_file)
                self.box_text = self._load(self.ocr_file)
                if sfx:
                    n = 0
                    row = self.trans.get(key) or []
                    for i, b in enumerate(self.regions.get(key) or []):
                        zh = str(row[i] if i < len(row) else '').strip()
                        if zh:
                            b['auto'] = False
                            b['kind'] = b.get('kind') or 'plain'
                            n += 1
                    self._save()
                    messagebox.showinfo(name, '本页识别 + 翻译完成,%d 个框已设为「参与嵌字」。' % n)
                else:
                    messagebox.showinfo(name, '本页识别 + 翻译完成。')
            except Exception as e:
                messagebox.showerror(name, str(e))
            self._load_page()

        self._run_job(name, cmd, env,
                      on_line=lambda l: self.status.config(text='%s: %s' % (name, l[:70])),
                      on_done=done)

    # ---------- OCR 识别 / 修改 ----------
    def run_ocr(self):
        """整本/当前页 OCR:后台线程 + 逐行进度。"""
        if self._any_task_running():
            self._job_busy_msg()
            return
        here, vpy, env = self._job_env()
        env['PYTHONIOENCODING'] = 'utf-8'
        cmd = [vpy, os.path.join(here, 'ocr_regions.py'), self.src_dir, '--lang', self.lang.get()]
        if self.scope.get() == 'page':
            cmd += ['--page', self._page_key()]
        self._run_job('识别', cmd, env,
                      on_line=lambda l: self.status.config(text='识别中: ' + l),
                      on_done=self._ocr_done)

    def _ocr_done(self, err, code, lines):
        if err:
            self.status.config(text='识别失败')
            messagebox.showerror('OCR 失败', err)
            return
        self.box_text = self._load(self.ocr_file)
        self._snapshot()
        self.refresh()
        # 按配置接「视觉引擎兜底」(空/极短框重读)
        cfg = _load_ocr_cfg()
        if cfg.get('mode') and cfg['mode'] != 'off':
            here, vpy, env = self._job_env()
            fb = os.path.join(here, 'ocr_fallback.py')
            if os.path.exists(fb):
                cmd = [vpy, fb, self.src_dir, '--mode', str(cfg['mode']),
                       '--min-chars', str(int(cfg['minChars'])),
                       '--max', str(int(cfg['maxPerBook'])),
                       '--short-auto', '1' if cfg.get('shortAuto', True) else '0',
                       '--short-max', str(int(cfg.get('shortMax', 5)))]
                if self.lang.get():
                    cmd += ['--lang', self.lang.get()]
                self._run_job('OCR兜底', cmd, env,
                              on_line=lambda l: self.status.config(text='OCR兜底: ' + l),
                              on_done=self._fallback_done)
                return
        messagebox.showinfo('识别完成', '识别结果已标在框旁(橙=原文,青=译文),双击框可分别修改')

    def _fallback_done(self, err, code, lines):
        """兜底结束:重新加载原文并汇报结果。"""
        self.box_text = self._load(self.ocr_file)
        self._snapshot()
        self.refresh()
        if err:
            self.status.config(text='OCR 兜底失败(本地 OCR 结果已保留)')
            messagebox.showwarning('OCR 兜底失败',
                                   '本地 OCR 已成功,但视觉引擎兜底失败:\n' + str(err)[:400])
            return
        summary = {}
        for ln in reversed(lines or []):
            ln = ln.strip()
            if ln.startswith('{') and 'candidates' in ln:
                try:
                    summary = json.loads(ln)
                except Exception:
                    pass
                break
        cand = summary.get('candidates', 0)
        fixed = summary.get('fixed', 0)
        failed = summary.get('failed', 0)
        skipped = summary.get('skipped_done', 0)
        # 兜底改了原文 → 用「同步」重新对齐译文配对(不弹窗)
        sync_note = ''
        try:
            if fixed:
                r = self.sync_pairs(quiet=True)
                if r:
                    sync_note = '\n已自动同步原文↔译文配对(%d 页)。' % r[0]
        except Exception:
            pass
        if cand == 0:
            self.status.config(text='OCR 兜底:没有需要重读的框(已兜底跳过 %d)' % skipped)
            return
        msg = ('视觉引擎兜底完成:\n候选 %d 框,修正 %d 框,失败 %d 框\n'
               'tokens: 输入 %s / 输出 %s' % (
                   cand, fixed, failed, summary.get('tokens_in', '?'), summary.get('tokens_out', '?'))
               + (('\n已兜底跳过(不重复花钱):%d 框' % skipped) if skipped else '')
               + sync_note)
        if summary.get('truncated'):
            msg += '\n(已达每本上限,剩余框未处理,可在设置里调高)'
        self.status.config(text='OCR 兜底:修正 %d / 候选 %d' % (fixed, cand))
        messagebox.showinfo('OCR 兜底完成', msg)

    # ---------- 自动标框 ----------
    # ---------- 通用后台任务:线程 + 流式输出 + 可取消 ----------
    def _job_state(self):
        if not hasattr(self, '_job'):
            self._job = {'running': False, 'proc': None, 'name': '', 'cancelled': False}
        return self._job

    def _job_running(self):
        return bool(self._job_state().get('running'))

    def _any_task_running(self):
        """统一判断:新任务器在跑,或旧的多步任务在跑。"""
        if self._job_running():
            return True
        return any(getattr(self, a, False) for a in
                   ('_ocr_running', '_detect_running', '_trans_running', '_sync_running', '_one_running'))

    def _job_busy_msg(self):
        st = self._job_state()
        messagebox.showinfo('提示', '正在执行「%s」,请先等它完成或点「取消当前任务」' % (st.get('name') or '任务'))

    def _run_job(self, name, cmd, env, on_line=None, on_done=None):
        """后台跑子进程:stdout 逐行回调 on_line(主线程),结束后回调 on_done(err, code, lines)。
        同一时间只允许一个任务。返回是否成功启动。"""
        st = self._job_state()
        if st['running']:
            self._job_busy_msg()
            return False
        st.update(running=True, name=name, proc=None, cancelled=False)
        self.status.config(text='%s:启动中...' % name)
        self.root.configure(cursor='watch')
        collected = []
        holder = {'proc': None}

        def worker():
            err = None
            code = 0
            try:
                proc = subprocess.Popen(
                    cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding='utf-8', errors='replace', bufsize=1,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                holder['proc'] = proc
                st['proc'] = proc
                for line in proc.stdout:
                    line = line.rstrip()
                    if not line:
                        continue
                    collected.append(line)
                    if on_line is not None:
                        self.root.after(0, lambda l=line: on_line(l))
                code = proc.wait()
                if code != 0 and not st.get('cancelled'):
                    tail = collected[-1] if collected else ''
                    err = '%s 失败(退出码 %d)%s' % (name, code, (': ' + tail) if tail else '')
                elif st.get('cancelled'):
                    err = None
            except Exception as e:
                err = str(e)
            self.root.after(0, lambda: self._job_finish(err, code, collected, on_done))

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _job_finish(self, err, code, collected, on_done):
        st = self._job_state()
        cancelled = bool(st.get('cancelled'))
        st.update(running=False, proc=None, name='', cancelled=False)
        self.root.configure(cursor='')
        if cancelled:
            self.status.config(text='已取消当前任务')
            return
        if on_done is not None:
            try:
                on_done(err, code, collected)
            except Exception as e:
                self.status.config(text='任务收尾出错')
                messagebox.showerror('任务出错', str(e))

    def cancel_job(self):
        """取消当前任务:杀掉子进程树(Windows 用 taskkill /T /F)。"""
        st = self._job_state()
        proc = st.get('proc')
        if not st.get('running'):
            self.status.config(text='当前没有正在运行的任务')
            return
        st['cancelled'] = True
        if proc is None:
            self.status.config(text='已请求取消(进程还没起来)')
            return
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                               capture_output=True, timeout=10)
            else:
                proc.terminate()
            self.status.config(text='已请求取消「%s」...' % (st.get('name') or '任务'))
        except Exception as e:
            messagebox.showerror('取消失败', str(e))

    def _shutdown_job(self):
        """窗口关闭前调用:终止还在跑的子进程,避免留下孤儿。"""
        st = self._job_state()
        proc = st.get('proc')
        st['cancelled'] = True
        if proc is not None:
            try:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/T', '/F', '/PID', str(proc.pid)],
                                   capture_output=True, timeout=5)
                else:
                    proc.terminate()
            except Exception:
                pass

    def _job_env(self):
        here = os.path.dirname(os.path.abspath(__file__))
        vpy = os.path.join(BASE, '_venv', 'Scripts', 'python.exe')
        env = dict(os.environ)
        env['TORCH_HOME'] = os.path.join(BASE, '_torchcache')
        env['HF_HOME'] = os.path.join(BASE, '_hfcache')
        env['EASYOCR_MODULE_PATH'] = os.path.join(BASE, '_easyocr')
        env['PYTHONIOENCODING'] = 'utf-8'
        try:
            # 正文/拟声是否抹除原字,由工作区里「原文处理」按类型的选择决定
            _cm = _load_ui_cfg().get('coverMem') or {}
            env['MANGA_BUBBLE_ERASE'] = '1' if _cm.get('body', 'cover') == 'erase' else '0'
            env['MANGA_SFX_ERASE'] = '1' if _cm.get('plain', 'overlay') == 'erase' else '0'
        except Exception:
            pass
        return here, vpy, env

    def _key(self, action):
        try:
            w = self.root.focus_get()
            if isinstance(w, (tk.Entry, tk.Text, ttk.Combobox, ttk.Entry)):
                return
        except Exception:
            pass
        if action == 'mode_box':
            self.mode.set('box')
        elif action == 'mode_paint':
            self.mode.set('paint')
        elif action in ('kind_body', 'kind_plain', 'kind_title'):
            k = action.split('_')[1]
            self.kind.set(k)
            self.cover.set('erase' if k == 'plain' else 'cover')
            try:
                self._on_kind_change()
            except Exception:
                pass
        elif action == 'cover_cycle':
            self._toggle_cover()
        elif action == 'gpu_toggle':
            # GPU 去字只对「抹除」生效:非抹除时按 G 不改变勾选(否则会"记住"一个看不见的勾)
            if self.cover.get() != 'erase':
                try:
                    self.status.config(text='GPU 去字只对「抹除」生效:请先把原文处理切到「抹除」')
                except Exception:
                    pass
                return
            self.gpu.set(not self.gpu.get())
        elif action == 'translate':
            self.translate_text()
        elif action == 'ocr':
            self.run_ocr()

    def _detect_flags(self):
        """自动标框参数:全部=自动区分正文/拟声词;气泡=只标气泡;拟声=只标气泡外文字。"""
        v = self.detect_mode.get()
        mode = 'bubble' if v == '只标气泡' else ('sfx' if v == '只标拟声词' else 'all')
        return ['--mode', mode]

    def _restore_tool_ui(self):
        """恢复上次的类型/原文处理/GPU/方向/字号/样式/字体/自动标框模式。"""
        t = _load_tool_ui()
        try:
            if t.get('kind') in ('body', 'plain', 'title'):
                self.kind.set(t['kind'])
            if t.get('cover') in ('overlay', 'erase', 'cover'):
                self.cover.set(t['cover'])
            if isinstance(t.get('gpu'), bool):
                self.gpu.set(t['gpu'])
            if t.get('dir_mode') in ('auto', 'v', 'h'):
                self.dir_mode.set(t['dir_mode'])
            if t.get('size'):
                self.size.set(str(t['size']))
            if isinstance(t.get('auto_size'), bool):
                self.auto_size.set(t['auto_size'])
            if t.get('detect_mode') in ('全部(自动区分)', '只标气泡', '只标拟声词'):
                self.detect_mode.set(t['detect_mode'])
            if t.get('mode') in ('box', 'paint'):
                self.mode.set(t['mode'])
            st = t.get('styles') or {}
            if st.get('body'):
                self.body_style_id.set(st['body'])
            if st.get('sfx'):
                self.sfx_style_id.set(st['sfx'])
            if st.get('title'):
                self.title_style_id.set(st['title'])
            ft = t.get('fonts') or {}
            if ft.get('body'):
                self.body_font.set(ft['body'])
            if ft.get('sfx'):
                self.sfx_font.set(ft['sfx'])
            if ft.get('title'):
                self.title_font.set(ft['title'])
        except Exception:
            pass

    def _attach_tool_ui_traces(self):
        self._tui_timer = None
        self._tui_ready = True
        for v in (self.kind, self.cover, self.gpu, self.dir_mode, self.size,
                  self.detect_mode, self.body_style_id, self.sfx_style_id,
                  self.title_style_id, self.body_font, self.sfx_font,
                  self.title_font, self.auto_size, self.mode):
            try:
                v.trace_add('write', lambda *a: self._schedule_save_tool_ui())
            except Exception:
                pass

    def _schedule_save_tool_ui(self):
        if not getattr(self, '_tui_ready', False) or self._syncing:
            return
        try:
            if getattr(self, '_tui_timer', None):
                self.root.after_cancel(self._tui_timer)
        except Exception:
            pass
        try:
            self._tui_timer = self.root.after(700, self._save_tool_ui_now)
        except Exception:
            pass

    def _toggle_force_trans(self):
        """工具栏「强制重译」与翻译设置共用同一配置项,避免两处状态不一致。"""
        self.trans_cfg['overwrite'] = bool(self.force_trans.get())
        try:
            _save_trans_cfg(self.trans_cfg)
        except Exception:
            pass
        try:
            self.status.config(text='强制重译:%s(翻译会%s覆盖已有译文)'
                               % ('开' if self.force_trans.get() else '关',
                                  '' if self.force_trans.get() else '不'))
        except Exception:
            pass

    def _save_tool_ui_now(self):
        self._tui_timer = None
        _save_tool_ui({
            'mode': self.mode.get(), 'kind': self.kind.get(), 'cover': self.cover.get(),
            'gpu': bool(self.gpu.get()), 'dir_mode': self.dir_mode.get(),
            'size': self.size.get(), 'auto_size': bool(self.auto_size.get()),
            'detect_mode': self.detect_mode.get(),
            'styles': {'body': self.body_style_id.get(), 'sfx': self.sfx_style_id.get(),
                       'title': self.title_style_id.get()},
            'fonts': {'body': self.body_font.get(), 'sfx': self.sfx_font.get(),
                      'title': self.title_font.get()},
        })

    def auto_detect(self):
        """自动标框:按范围(当前页/整本)检测气泡内文字。"""
        if self._job_running() or getattr(self, '_detect_running', False) or getattr(self, '_ocr_running', False):
            messagebox.showinfo('提示', '正在处理中,请稍候...')
            return
        if self.scope.get() == 'book':
            self._detect_book()
        else:
            self._detect_page()

    def _detect_page(self):
        """当前页自动标框:后台线程 + 流式日志。"""
        if self._job_running():
            self._job_busy_msg()
            return
        here, vpy, env = self._job_env()
        img_path = os.path.join(self.src_dir, self.pages[self.idx])
        dflag = self._detect_flags()
        cmd = [vpy, os.path.join(here, 'detect_boxes.py'), img_path] + dflag
        self._run_job('自动标框(本页)', cmd, env,
                      on_line=lambda l: self.status.config(text='自动标框中: ' + l),
                      on_done=self._detect_page_done)

    def _detect_page_done(self, err, code, lines):
        if err:
            self.status.config(text='自动标框失败')
            messagebox.showerror('自动标框失败', err)
            return
        boxes = []
        dropped = 0
        try:
            data = json.loads(lines[-1]) if lines else {}
            if isinstance(data, dict):
                boxes = data.get('boxes', [])
                dropped = data.get('dropped', 0)
            else:
                boxes = data
        except Exception as e:
            self.status.config(text='自动标框失败')
            messagebox.showerror('自动标框失败', '解析结果失败: %s' % e)
            return
        added = 0
        skipped = 0
        for b in boxes:
            k = b.get('kind') or 'body'      # 检测脚本会区分 气泡内=正文 / 气泡外=拟声词
            dirm = self.dir_mode.get()
            sid = {'body': self.body_style_id.get() or styles.DEFAULT_BODY,
                   'plain': self.sfx_style_id.get() or styles.DEFAULT_SFX,
                   'title': self.title_style_id.get() or styles.DEFAULT_TITLE}[k]
            _sf = self._style_fields(sid)
            _nb = {
                'kind': k,
                'cover': 'overlay' if k == 'plain' else 'cover',
                'vertical': 'auto' if dirm == 'auto' else (dirm == 'v'),
                'size': self._size_val(),
                'erase': False,
                'sfx': (k == 'plain'),
                'style': _sf['style'], 'color': _sf['color'], 'outline': _sf['outline'],
                'x': b['x'], 'y': b['y'], 'w': b['w'], 'h': b['h'],
                'auto': True,
            }
            if k == 'plain' and self.gpu.get():
                _nb['gpu'] = True
            # 已经有标注的位置不再重复标(避免"把已标注的框重新标一遍")
            if any(_box_overlap(_nb, eb) for eb in self.page_boxes):
                skipped += 1
                continue
            self.page_boxes.append(_nb)
            added += 1
        self.refresh()
        self.status.config(text='自动标框:本页新增 %d 个框(跳过已有标注 %d 个,排除 %d 个拟声词/无框文字)'
                           % (added, skipped, dropped))
        self.pageinfo.config(text='%s · 自动标框 +%d(跳过重复 %d)' % (
            self.pageinfo.cget('text'), added, skipped))

    def _detect_book(self):
        """整本自动标框:后台线程 + 流式日志。"""
        if self._job_running():
            self._job_busy_msg()
            return
        here, vpy, env = self._job_env()
        self._save()
        bflag = self._detect_flags()
        cmd = [vpy, os.path.join(here, 'detect_book.py'), self.src_dir] + bflag
        self._run_job('自动标框(整本)', cmd, env,
                      on_line=lambda l: self.status.config(text='整本自动标框中: ' + l),
                      on_done=self._detect_book_done)

    def _detect_book_done(self, err, code, lines):
        if err:
            self.status.config(text='整本自动标框失败')
            messagebox.showerror('整本自动标框失败', err)
            return
        summary = {}
        try:
            summary = json.loads(lines[-1]) if lines else {}
        except Exception:
            summary = {}
        self.regions = self._load(self.regions_file)
        self._snapshot()
        self._load_page()
        self.status.config(text='整本自动标框完成:新增 %s 个框,排除 %s 个' % (
            summary.get('boxes', 0), summary.get('dropped', 0)))
        messagebox.showinfo('整本自动标框完成',
                            '处理 %s 页\n新增 %s 个框\n排除 %s 个拟声词/无框文字' % (
                                summary.get('pages', 0), summary.get('boxes', 0), summary.get('dropped', 0)))

    # ---------- 一键识别(标框 → OCR) ----------
    def one_click(self):
        """一键识别:整本自动标框 → 整本 OCR(与「范围」无关,始终处理整本)。

        状态栏实时显示两个脚本的进度行。处理完自动重载当前页数据。
        """
        if self._job_running() or getattr(self, '_ocr_running', False):
            messagebox.showinfo('提示', '正在处理中,请稍候...')
            return
        import threading, queue
        here, vpy, env = self._job_env()
        self._save()
        self._ocr_running = True
        self._one_queue = queue.Queue()
        self.status.config(text='一键识别:整本自动标框中...')
        self.root.configure(cursor='watch')
        q = self._one_queue

        def stream(cmd, timeout):
            """跑子进程,逐行把进度推到状态栏,返回 (退出码, 全部行, 错误尾巴)。

            关键:stderr 合并进 stdout —— 否则子进程把日志写满 stderr 管道会卡死;
            另起看门狗线程,超时直接杀进程,避免永久卡住。
            """
            import subprocess as sp
            lines = []
            p = sp.Popen(cmd, env=env, stdout=sp.PIPE, stderr=sp.STDOUT,
                         text=True, encoding='utf-8', errors='replace', bufsize=1,
                         creationflags=getattr(sp, 'CREATE_NO_WINDOW', 0))
            killed = {'timeout': False}

            def watchdog():
                try:
                    p.wait(timeout=timeout)
                except Exception:
                    killed['timeout'] = True
                    try:
                        p.kill()
                    except Exception:
                        pass

            threading.Thread(target=watchdog, daemon=True).start()
            for raw in iter(p.stdout.readline, ''):
                ln = raw.rstrip()
                if not ln:
                    continue
                lines.append(ln)
                # 只把「进度/关键」行推到状态栏,避免 INFO 日志刷屏
                if ('进度' in ln) or ('完成' in ln) or ('新增' in ln):
                    self.root.after(0, lambda l=ln: self.status.config(text='一键识别: ' + l))
            code = p.wait()
            if killed['timeout']:
                raise RuntimeError('处理超时(%d 秒),已终止。可改用「自动标框」+「自动识别」分步执行' % timeout)
            return code, lines, ''

        def worker():
            err_msg = None
            info = ''
            try:
                # ---- 1) 整本自动标框 ----
                bflag = self._detect_flags()
                code, lines, serr = stream(
                    [vpy, os.path.join(here, 'detect_book.py'), self.src_dir] + bflag, 7200)
                if code != 0:
                    raise RuntimeError((serr or '')[-600:] or '自动标框失败')
                meta = {}
                for ln in reversed(lines):
                    if ln.strip().startswith('{'):
                        try:
                            meta = json.loads(ln)
                        except Exception:
                            meta = {}
                        break
                n_pages = meta.get('pages', 0)
                n_boxes = meta.get('boxes', 0)
                # ---- 2) 整本 OCR(不带 --page)----
                code2, lines2, serr2 = stream(
                    [vpy, os.path.join(here, 'ocr_regions.py'), self.src_dir, '--lang', self.lang.get()], 7200)
                if code2 != 0:
                    raise RuntimeError((serr2 or '')[-600:] or 'OCR 失败')
                ocr_pages = 0
                for ln in reversed(lines2):
                    if 'OCR 完成' in ln:
                        try:
                            ocr_pages = int(ln.split('OCR 完成:')[1].strip().split(' ')[0])
                        except Exception:
                            pass
                        break
                info = '整本 %d 页,新增框 %d 个,OCR %d 页' % (n_pages, n_boxes, ocr_pages)
            except Exception as e:
                err_msg = str(e)
            q.put((err_msg, info))

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(200, self._poll_one)

    def _poll_one(self):
        import queue
        try:
            err, info = self._one_queue.get_nowait()
        except queue.Empty:
            if getattr(self, '_ocr_running', False):
                self.root.after(200, self._poll_one)
            return
        self._ocr_running = False
        self.root.configure(cursor='')
        if err:
            self.status.config(text='一键识别失败')
            messagebox.showerror('一键识别失败', err)
            return
        self.regions = self._load(self.regions_file)
        self._snapshot()
        self.box_text = self._load(self.ocr_file)
        self.trans = self._load(self.trans_file)
        self._snapshot()
        self._load_page()
        messagebox.showinfo('一键识别完成', f"{info}。\n橙色为原文,青色为译文,双击可修改。\n(一键识别始终处理整本;只做当前页请用「自动识别(OCR)」)")

    def _box_at(self, e):
        for i, b in enumerate(self.page_boxes):
            x0, y0 = b['x'] * self._scale, b['y'] * self._scale
            x1, y1 = (b['x'] + b['w']) * self._scale, (b['y'] + b['h']) * self._scale
            if x0 <= e.x <= x1 and y0 <= e.y <= y1:
                return i
        return -1

    def on_double(self, e):
        self._dbl = True          # 双击期间不让 on_up 建框/选框
        try:
            self._drag = None
            self._paint_pts = []
            i = self._box_at(e)
            if i < 0:
                return
            self._edit_texts(i)
        finally:
            self._dbl = False

    def _save_texts(self):
        try:
            merged = self._merge_save(self.ocr_file, self.box_text,
                                      getattr(self, '_base_text', self.box_text))
            with open(self.ocr_file, 'w', encoding='utf-8') as f:
                json.dump(merged, f, ensure_ascii=False, indent=1)
            self.box_text = merged
        except Exception:
            pass
        try:
            merged = self._merge_save(self.trans_file, self.trans,
                                      getattr(self, '_base_trans', self.trans))
            with open(self.trans_file, 'w', encoding='utf-8') as f:
                json.dump(merged, f, ensure_ascii=False, indent=1)
            self.trans = merged
        except Exception:
            pass
        self._snapshot()

    def _edit_texts(self, i):
        key = self._page_key()
        texts = self.box_text.setdefault(key, [])
        trans = self.trans.setdefault(key, [])
        while len(texts) < len(self.page_boxes):
            texts.append('')
        while len(trans) < len(self.page_boxes):
            trans.append('')
        dlg = tk.Toplevel(self.root)
        dlg.title(f'框[{i}] 原文 / 译文')
        dlg.geometry('620x230')
        dlg.transient(self.root)
        tk.Label(dlg, text='原文(OCR识别,可改):').pack(anchor='w', padx=10, pady=(10, 2))
        e1 = tk.Entry(dlg, width=80)
        e1.pack(padx=10, fill=tk.X)
        e1.insert(0, texts[i])
        tk.Label(dlg, text='译文(中文,可改):').pack(anchor='w', padx=10, pady=(10, 2))
        e2 = tk.Entry(dlg, width=80)
        e2.pack(padx=10, fill=tk.X)
        e2.insert(0, trans[i])

        def ok():
            texts[i] = e1.get()
            trans[i] = e2.get()
            self.box_text[key] = texts
            self.trans[key] = trans
            # 人工改过字 → 该框标记为"已确认",参与后续嵌字
            if i < len(self.page_boxes):
                self.page_boxes[i]['auto'] = False
            self._save_texts()
            self._save()
            dlg.destroy()
            self.refresh()

        bf = tk.Frame(dlg)
        bf.pack(pady=10)
        tk.Button(bf, text='保存', command=ok, width=10).pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text='取消', command=dlg.destroy, width=10).pack(side=tk.LEFT, padx=6)
        e1.focus_set()
        dlg.bind('<Return>', lambda ev: ok())
        dlg.bind('<Escape>', lambda ev: dlg.destroy())


def _engine_status():
    """检测本地引擎是否齐全。返回 [(标签, 是否可用, 缺失说明)]。"""
    base = BASE
    vpy = os.path.join(base, '_venv', 'Scripts', 'python.exe')
    site = os.path.join(base, '_venv', 'Lib', 'site-packages')
    items = []
    items.append(('Python 环境(_venv)', os.path.exists(vpy), '缺少 _venv,无法运行 OCR/去字'))
    items.append(('PyTorch(CUDA)', os.path.isdir(os.path.join(site, 'torch')), '缺少 torch'))
    items.append(('日文 OCR(manga-ocr)', os.path.isdir(os.path.join(site, 'manga_ocr')), '缺少 manga-ocr'))
    items.append(('韩文 OCR(easyocr)', os.path.isdir(os.path.join(site, 'easyocr')), '缺少 easyocr'))
    items.append(('GPU 去字(iopaint)', os.path.isdir(os.path.join(site, 'iopaint')), '缺少 iopaint'))
    items.append(('LaMa 模型', os.path.exists(os.path.join(base, '_torchcache', 'hub', 'checkpoints', 'big-lama.pt')),
                  '缺少 big-lama.pt'))
    items.append(('manga-ocr 模型', os.path.isdir(os.path.join(base, '_hfcache', 'hub', 'models--kha-white--manga-ocr-base')),
                  '缺少 manga-ocr 模型缓存'))
    items.append(('EasyOCR 模型', os.path.isdir(os.path.join(base, '_easyocr', 'model')), '缺少 EasyOCR 模型'))
    return items


def _repair_keyword(missing):
    """生成交给 DSH AI 的修复关键词。"""
    lines = [
        f'请帮我在 {BASE} 修复漫画汉化工具缺失的本地引擎。',
        '',
        '当前缺失:' + '、'.join(missing),
        '',
        '要求:',
        '1. 检查 _venv(虚拟环境)是否存在,没有就创建;',
        '2. 用 _venv 的 pip 安装缺失的包:',
        '   - torch / torchvision(CUDA 版,匹配本机显卡)',
        '   - manga-ocr(Manga OCR,日文)',
        '   - easyocr(韩文)',
        '   - iopaint(LaMa GPU 去字)',
        '3. 下载模型缓存到:',
        '   - _torchcache/hub/checkpoints/big-lama.pt(LaMa 模型)',
        '   - _hfcache(manga-ocr 模型)',
        '   - _easyocr/model(EasyOCR 检测/韩文模型)',
        '4. 装好后运行 mark_tool.py 的引擎检测,确认全部可用;',
        '5. 全部装到 E 盘,不要占 C 盘。',
    ]
    return '\n'.join(lines)


def _show_engine_help(parent, statuses):
    """引擎检测结果 + 修复帮助窗口。"""
    dlg = tk.Toplevel(parent)
    dlg.title('引擎检测与修复帮助')
    dlg.geometry('760x560')
    dlg.transient(parent)

    frame = tk.Frame(dlg)
    frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)
    sb = tk.Scrollbar(frame)
    sb.pack(side=tk.RIGHT, fill=tk.Y)
    # width=1 + expand=True 让 Text 跟随窗口宽度;wrap='char' 保证中文长句也能折行
    txt = tk.Text(frame, width=1, wrap='char', font=('Microsoft YaHei', 10), yscrollcommand=sb.set)
    txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    sb.config(command=txt.yview)

    missing = [label for label, ok, _ in statuses if not ok]
    txt.insert('end', '【引擎检测结果】\n')
    for label, ok, hint in statuses:
        txt.insert('end', f'  {"✅" if ok else "❌"} {label}   {"" if ok else "(" + hint + ")"}\n')

    txt.insert('end', '\n【缺失时怎么修复】\n')
    if not missing:
        txt.insert('end', '  所有引擎齐全,无需修复。\n')
    else:
        txt.insert('end', '  1. 点下方「复制修复关键词」\n')
        txt.insert('end', '  2. 打开 DSH(DeepSeek Harness)\n')
        txt.insert('end', '  3. 新建一个工作区/会话,把关键词粘贴发送\n')
        txt.insert('end', '  4. 交给 DSH 里的 AI 自动完成安装与修复\n')
        txt.insert('end', '  5. 修复完成后重新打开本工具即可\n')

    txt.insert('end', '\n【需要安装什么】\n')
    for label, ok, hint in statuses:
        if not ok:
            txt.insert('end', f'  · {label}:{hint}\n')

    txt.insert('end', '\n提示:安装体积较大(约 5-6 GB),请确保 E 盘有足够空间,'
                      '并全程装到 E 盘不要占 C 盘。\n')
    txt.config(state='disabled')

    kw = _repair_keyword(missing) if missing else '引擎已齐全,无需修复。'

    def copy_kw():
        try:
            dlg.clipboard_clear()
            dlg.clipboard_append(kw)
            messagebox.showinfo('已复制', '修复关键词已复制到剪贴板,\n请粘贴到 DSH 新建的工作区里。')
        except Exception as e:
            messagebox.showerror('复制失败', str(e))

    bf = tk.Frame(dlg)
    bf.pack(pady=8)
    tk.Button(bf, text='复制修复关键词', command=copy_kw, width=16).pack(side=tk.LEFT, padx=8)
    tk.Button(bf, text='关闭', command=dlg.destroy, width=10).pack(side=tk.LEFT, padx=8)


def _box_overlap(a, b, iou_thr=0.25):
    """两个框是否重叠(中心落在对方内 或 IoU>阈值)。自动标框据此跳过已标注的框。"""
    try:
        acx, acy = a['x'] + a['w'] / 2.0, a['y'] + a['h'] / 2.0
        if b['x'] <= acx <= b['x'] + b['w'] and b['y'] <= acy <= b['y'] + b['h']:
            return True
        bcx, bcy = b['x'] + b['w'] / 2.0, b['y'] + b['h'] / 2.0
        if a['x'] <= bcx <= a['x'] + a['w'] and a['y'] <= bcy <= a['y'] + a['h']:
            return True
        x0 = max(a['x'], b['x'])
        y0 = max(a['y'], b['y'])
        x1 = min(a['x'] + a['w'], b['x'] + b['w'])
        y1 = min(a['y'] + a['h'], b['y'] + b['h'])
        if x1 > x0 and y1 > y0:
            inter = (x1 - x0) * (y1 - y0)
            union = a['w'] * a['h'] + b['w'] * b['h'] - inter
            if union > 0 and inter / float(union) > iou_thr:
                return True
    except Exception:
        pass
    return False


def _norm_box(b):
    """兼容旧字段,并在内存里补齐新字段(kind / cover / vertical)。

    旧数据:erase/nobox/sfx 保持原有语义,不会因为新版本改变旧本的嵌字效果。
    """
    b = dict(b)
    if 'erase' not in b:
        b['erase'] = not b.pop('nobox', False)
    b.setdefault('sfx', bool(b.get('points')))
    if 'kind' not in b:
        b['kind'] = styles.kind_of(b)
    if 'cover' not in b:
        if not b.get('erase', True):
            b['cover'] = 'keep'
        elif b['kind'] in ('body', 'title'):
            b['cover'] = 'cover'
        else:
            b['cover'] = 'erase'
    return b


def _last_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), '_last_folder.txt')


def _trans_cfg_file():
    # 双端共享(桌面端与网页设置页读写同一个文件)
    return os.path.join(os.path.expanduser('~'), '.manga-workflow', 'trans.json')



def _load_trans_cfg():
    d = {'engines': ['ai'], 'proxy': '', 'ai': {}, 'overwrite': True}
    try:
        d.update(json.load(open(_trans_cfg_file(), encoding='utf-8')))
    except Exception:
        pass
    if not isinstance(d.get('engines'), list) or not d['engines']:
        d['engines'] = ['ai']
    if not isinstance(d.get('ai'), dict):
        d['ai'] = {}
    if not isinstance(d.get('overwrite'), bool):
        d['overwrite'] = True
    return d


def _save_trans_cfg(d):
    try:
        p = _trans_cfg_file()
        dd = os.path.dirname(p)
        if dd and not os.path.isdir(dd):
            os.makedirs(dd, exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


# ---------- 双端共享的界面设置(~/.manga-workflow/settings.json) ----------
# sidebarEnabled      : 是否在 DSH 侧边栏显示「漫画工作台」(双端共享)
# rememberPathWeb     : 网页端是否记住上次路径(网页端改)
# rememberPathDesktop : 桌面端是否记住上次路径(桌面端改)
_UI_DEFAULTS = {'sidebarEnabled': True, 'bannerEnabled': True, 'rememberPathWeb': True,
                'rememberPathDesktop': True, 'bubbleErase': True, 'sfxErase': False,
                # 原文处理记忆:coverMem/gpuMem 是 dict,rememberErase 是开关。
                # 之前没列在这里,导致桌面端选完类型/记忆也在回写时被丢掉。
                'rememberErase': True, 'coverMem': None, 'gpuMem': None}


def _version_cache_file():
    return os.path.join(os.path.expanduser('~'), '.manga-workflow', 'version.json')


def _version_check(force=False):
    """查 GitHub 最新版本;每天首次自动查一次(force=True 强制)。失败返回 ok=False。"""
    import urllib.request
    today = __import__('datetime').date.today().isoformat()
    cur = APP_VERSION.lstrip('Vv')
    cache = {}
    try:
        with open(_version_cache_file(), encoding='utf-8') as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    if (not force) and cache.get('date') == today and cache.get('latest'):
        return {'ok': True, 'current': cur, 'latest': cache.get('latest', ''),
                'stable': cache.get('stable', cache.get('latest', '')),
                'beta': cache.get('beta', cache.get('latest', '')),
                'url': cache.get('url', ''), 'stableUrl': cache.get('stableUrl', ''),
                'hasBetaUpdate': cache.get('hasBetaUpdate'), 'hasStableUpdate': cache.get('hasStableUpdate'),
                'cached': True}
    req = urllib.request.Request(
        'https://api.github.com/repos/YiDaWuYi/dsh-manga-workflow/releases?per_page=10',
        headers={'User-Agent': 'dsh-manga-version-check', 'Accept': 'application/vnd.github+json'})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            arr = json.loads(r.read().decode('utf-8', 'replace'))
        def _v(x):
            try:
                return tuple(int(p) for p in str(x).lstrip('Vv').split('.'))
            except Exception:
                return (0,)
        rels = [x for x in (arr if isinstance(arr, list) else [])
                if x and not x.get('draft') and not x.get('prerelease')]
        rels = sorted(rels, key=lambda x: _v(x.get('tag_name')), reverse=True)
        if not rels:
            raise RuntimeError('no releases')
        beta = str(rels[0].get('tag_name') or '').lstrip('Vv')
        stable_rel = rels[1] if len(rels) > 1 else rels[0]
        stable = str(stable_rel.get('tag_name') or '').lstrip('Vv')
        out = {'date': today, 'latest': beta, 'beta': beta, 'stable': stable,
               'url': rels[0].get('html_url', ''), 'stableUrl': stable_rel.get('html_url', ''),
               'hasBetaUpdate': _v(beta) > _v(cur), 'hasStableUpdate': _v(stable) > _v(cur),
               'checkedAt': today}
        try:
            d = os.path.dirname(_version_cache_file())
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(_version_cache_file(), 'w', encoding='utf-8') as f:
                json.dump(out, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        return {'ok': True, 'current': cur, 'cached': False, **out}
    except Exception as e:
        return {'ok': False, 'current': cur, 'error': str(e), 'latest': cache.get('latest', '')}


def _tool_ui_file():
    return os.path.join(os.path.expanduser('~'), '.manga-workflow', 'tool_ui.json')


def _load_tool_ui():
    try:
        with open(_tool_ui_file(), encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_tool_ui(d):
    try:
        p = _tool_ui_file()
        dd = os.path.dirname(p)
        if dd and not os.path.isdir(dd):
            os.makedirs(dd, exist_ok=True)
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _ui_cfg_file():
    return os.path.join(os.path.expanduser('~'), '.manga-workflow', 'settings.json')


def _load_ui_cfg():
    out = dict(_UI_DEFAULTS)
    try:
        with open(_ui_cfg_file(), encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k, v in d.items():
                if k == 'file':
                    continue
                # 布尔与对象都要认(以前只认 bool,coverMem/gpuMem 读不回来)
                if isinstance(v, (bool, dict)):
                    out[k] = v
    except Exception:
        pass
    return out


def _save_ui_cfg(patch):
    raw = {}
    try:
        with open(_ui_cfg_file(), encoding='utf-8') as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            raw = loaded          # 保留未知键,避免回写时被抹掉
    except Exception:
        raw = {}
    cur = _load_ui_cfg()
    for k, v in (patch or {}).items():
        if k == 'file':
            continue
        # 同样:布尔与对象都写(以前只写 bool,coverMem/gpuMem 永远存不进去)
        if isinstance(v, (bool, dict)):
            cur[k] = v
    merged = dict(raw)
    merged.update(cur)
    p = _ui_cfg_file()
    d = os.path.dirname(p)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(merged, f, ensure_ascii=False, indent=2)
    return cur


def _load_last():
    if not _load_ui_cfg().get('rememberPathDesktop', True):
        return ''
    try:
        p = open(_last_file(), encoding='utf-8').read().strip()
        return p if os.path.isdir(p) else ''
    except Exception:
        return ''


def _save_last(d):
    if not _load_ui_cfg().get('rememberPathDesktop', True):
        return
    try:
        open(_last_file(), 'w', encoding='utf-8').write(d)
    except Exception:
        pass


def _apply_window_icon(root):
    """窗口/任务栏图标:优先用高分辨率 PNG(iconphoto),失败再退回 .ico。

    说明:Windows 用 ico 时任务栏固定取 16/24px 小图,插画会糊;
    改用 1024/512 PNG 交给系统缩放,观感通常更好(部分 Electron 应用也这么做)。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    ico = os.path.join(here, 'app.ico')
    pngs = [os.path.join(here, f) for f in ('icon-1024.png', 'icon-512.png', 'icon.png')]
    ok_png = False
    for png in pngs:
        try:
            if not os.path.exists(png):
                continue
            _img = tk.PhotoImage(file=png)
            root.iconphoto(True, _img)
            root._icon_refs = getattr(root, '_icon_refs', []) + [_img]   # 防止被 GC
            ok_png = True
            break
        except Exception:
            continue
    if not ok_png:
        try:
            if os.path.exists(ico):
                root.iconbitmap(default=ico)
        except Exception:
            pass


def _open_editor(src, regions):
    _save_last(src)          # 记住本次工作目录
    root = tk.Tk()
    root.title("漫画汉化 · 标框工具 " + APP_VERSION)
    _apply_window_icon(root)
    root.geometry("1680x1020")
    try:
        # 允许缩窄:最小 1024×640(原先 1500×700 导致“只能拉高、不能缩窄”)
        root.minsize(1024, 640)
    except Exception:
        pass
    try:
        root.state('zoomed')   # Windows 下最大化,保证整页可见
    except Exception:
        pass
    MarkTool(root, src, regions)
    root.mainloop()


def _dsh_bridge_info():
    """读取 host 写的本机桥信息(端口+令牌);不可用返回 None。"""
    import urllib.request
    p = os.path.join(os.path.expanduser('~'), '.manga-workflow', 'host.json')
    try:
        with open(p, encoding='utf-8') as f:
            d = json.load(f)
        port = int(d.get('port'))
        token = str(d.get('token') or '')
        if not port or not token:
            return None
        req = urllib.request.Request('http://127.0.0.1:%d/ping' % port)
        with urllib.request.urlopen(req, timeout=2) as r:
            j = json.loads(r.read().decode('utf-8', 'replace'))
        if not j.get('ok'):
            return None
        return {'port': port, 'token': token}
    except Exception:
        return None


def _dsh_translate_via_bridge(folder, page=None, timeout=1800, overwrite=True):
    """调用 host 桥,用 DSH 已配置模型翻译该文件夹(可指定单页);返回完成条数。"""
    import urllib.request
    info = _dsh_bridge_info()
    if not info:
        raise RuntimeError('DSH 未在运行或未加载插件(找不到本机桥)')
    url = 'http://127.0.0.1:%d/translate-dsh' % info['port']
    body = json.dumps({'folder': folder, 'page': page or None,
                       'overwrite': bool(overwrite)}).encode('utf-8')
    req = urllib.request.Request(url, data=body, method='POST', headers={
        'Content-Type': 'application/json',
        'x-manga-token': info['token'],
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        j = json.loads(r.read().decode('utf-8', 'replace'))
    if not j.get('ok'):
        raise RuntimeError(j.get('error') or 'DSH 翻译失败')
    return int(j.get('done') or 0)


def _bridge_call(pathname, body=None, timeout=30):
    """调用 DSH 桥的 JSON 接口;返回 (ok, data|错误文本)。"""
    import urllib.request
    info = _dsh_bridge_info()
    if not info:
        return False, 'DSH 未在运行(找不到本机桥)'
    url = 'http://127.0.0.1:%d%s' % (info['port'], pathname)
    data = None
    headers = {'x-manga-token': info['token']}
    method = 'GET'
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
        method = 'POST'
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode('utf-8', 'replace'))
        if not j.get('ok'):
            return False, j.get('error') or '未知错误'
        return True, j
    except Exception as e:
        return False, str(e)


def _bridge_json(pathname, body=None, timeout=120):
    """像 _bridge_call,但不要求返回体带 ok:true(panel 的 setup/status 就没有)。
    返回 (dict|None, 错误文本)。"""
    import urllib.request
    info = _dsh_bridge_info()
    if not info:
        return None, 'DSH 未在运行(找不到本机桥)'
    url = 'http://127.0.0.1:%d%s' % (info['port'], pathname)
    data = None
    headers = {'x-manga-token': info['token']}
    method = 'GET'
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
        method = 'POST'
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'replace')), ''
    except Exception as e:
        return None, str(e)


def _test_ai_text(model, api_base, api_key):
    """测试 AI 翻译接口:发一句日文,看能否返回中文。返回 (ok, 说明)。"""
    import time as _t
    import urllib.request
    url = (api_base or '').rstrip('/') + '/chat/completions'
    payload = json.dumps({
        'model': model,
        'messages': [
            {'role': 'system', 'content': '把日文翻译成简体中文,只输出译文。'},
            {'role': 'user', 'content': 'これはテストです。'},
        ],
        'max_tokens': 300,
        'stream': False,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
    t0 = _t.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode('utf-8', 'replace')
        ms = int((_t.time() - t0) * 1000)
        reply = ''
        try:
            d = json.loads(body)
            _msg = ((d.get('choices') or [{}])[0].get('message') or {})
            reply = _msg.get('content') or _msg.get('reasoning_content') or ''
        except Exception:
            pass
        reply = str(reply).strip()[:60]
        ok = any('\u4e00' <= ch <= '\u9fff' for ch in reply)
        if ok:
            return True, '翻译接口可用 ✅  延迟 %dms  返回「%s」' % (ms, reply)
        return False, '接口通了但返回不是中文 ⚠️  返回「%s」' % reply
    except Exception as e:
        detail = ''
        try:
            detail = e.read().decode('utf-8', 'replace')[:220]
        except Exception:
            pass
        return False, ('翻译接口失败 ❌  %s %s' % (e, detail)).strip()


# ---------------- 设置:视觉模型 / API(与网页端共用 settings.json) ----------------

def _settings_path():
    # modlens(DSH 识图桥)的配置:providers.openai 就是它的 OpenAI 兼容视觉后端
    return os.path.join(os.path.expanduser('~'), '.modlens', 'config.json')


def _load_settings():
    default = {
        'model': 'kimi-k3',
        'apiBase': 'https://api.moonshot.cn/v1',
        'apiKey': '',
    }
    try:
        with open(_settings_path(), encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return dict(default)
    prov = (d or {}).get('providers') if isinstance(d, dict) else None
    if not isinstance(prov, dict):
        prov = {}
    v = prov.get('openai') if isinstance(prov.get('openai'), dict) else {}
    return {
        'model': str(v.get('model') or default['model']),
        'apiBase': str(v.get('baseUrl') or default['apiBase']),
        'apiKey': str(v.get('apiKey') or ''),
    }


def _save_settings(v):
    path = _settings_path()
    try:
        with open(path, encoding='utf-8') as f:
            base = json.load(f) or {}
    except Exception:
        base = {}
    if not isinstance(base, dict):
        base = {}
    prov = base.get('providers')
    if not isinstance(prov, dict):
        prov = {}
    cur = prov.get('openai') if isinstance(prov.get('openai'), dict) else {}
    entry = dict(cur)
    entry['baseUrl'] = v.get('apiBase', '')
    entry['apiKey'] = v.get('apiKey', '')
    entry['model'] = v.get('model', '')
    entry.setdefault('structuredOutput', True)
    entry.setdefault('extraBody', {'thinking': {'type': 'disabled'}})
    prov['openai'] = entry
    base['providers'] = prov
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(base, f, ensure_ascii=False, indent=2)


def _mask_key(k):
    if not k:
        return ''
    if len(k) <= 8:
        return '****'
    return k[:4] + '****' + k[-4:]


def _test_vision_api(model, api_base, api_key):
    """POST {apiBase}/chat/completions,返回 (ok, 说明)。"""
    import time as _time
    import urllib.request
    url = api_base.rstrip('/') + '/chat/completions'
    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': 'ping'}],
        'max_tokens': 8,
        'stream': False,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
    t0 = _time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode('utf-8', 'replace')
        ms = int((_time.time() - t0) * 1000)
        reply = ''
        try:
            data = json.loads(body)
            reply = ((data.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
        except Exception:
            pass
        tail = '  返回「%s」' % str(reply)[:60] if reply else ''
        return True, '连接成功 ✅  延迟 %dms%s' % (ms, tail)
    except Exception as e:
        ms = int((_time.time() - t0) * 1000)
        detail = ''
        try:
            detail = e.read().decode('utf-8', 'replace')[:300]
        except Exception:
            pass
        return False, ('连接失败 ❌  %s %s' % (e, detail)).strip() + '  (%dms)' % ms


def _test_vision_chat(model, api_base, api_key):
    """发一张"白底绿三角"的图给模型,验证它真会看图。返回 (ok, 说明)。"""
    import base64
    import io as _io
    import time as _time
    import urllib.request
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        return False, '缺少 Pillow,无法生成测试图:' + str(e)

    size = 128
    im = Image.new('RGB', (size, size), (255, 255, 255))
    ImageDraw.Draw(im).polygon(
        [(size // 2, 12), (12, size - 12), (size - 12, size - 12)], fill=(0, 170, 60))
    buf = _io.BytesIO()
    im.save(buf, format='PNG')
    b64 = base64.b64encode(buf.getvalue()).decode('ascii')

    url = api_base.rstrip('/') + '/chat/completions'
    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': '这张图里是什么形状、什么颜色?只回答"形状,颜色",例如:三角形,绿色'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + b64}},
        ]}],
        'max_tokens': 40,
        'stream': False,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
    t0 = _time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode('utf-8', 'replace')
    except Exception as e:
        ms = int((_time.time() - t0) * 1000)
        detail = ''
        try:
            detail = e.read().decode('utf-8', 'replace')[:220]
        except Exception:
            pass
        low = (str(e) + detail).lower()
        hint = '\n提示:这个模型/接口可能不支持图片输入' if any(
            k in low for k in ('image', 'vision', 'multimodal', 'content')) else ''
        return False, ('识图测试失败 ❌  %s %s' % (e, detail)).strip() + '  (%dms)%s' % (ms, hint)

    ms = int((_time.time() - t0) * 1000)
    reply = ''
    try:
        data = json.loads(body)
        reply = ((data.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    except Exception:
        pass
    reply = str(reply)[:120]
    low = reply.lower()
    if ('绿' in reply or 'green' in low) and ('三角' in reply or 'triangle' in low):
        return True, '识图成功 ✅  延迟 %dms  模型回答「%s」' % (ms, reply)
    return False, ('接口通了但没看懂图 ⚠️  延迟 %dms  模型回答「%s」\n'
                   '期望「三角形,绿色」——该模型可能不支持视觉,或图片输入被忽略。') % (ms, reply)


# ---------------- 样式预览(和最终嵌字用同一套渲染) ----------------
_STYLE_PHOTO = {}          # (id,w,h) -> PhotoImage(防止被回收)


def _style_preview_photo(style_id, w=54, h=30, font=''):
    """用与嵌字完全相同的渲染器,画一张小样式缩略图(工具栏用)。"""
    key = (style_id, w, h, font or '')
    if key in _STYLE_PHOTO:
        return _STYLE_PHOTO[key]
    preset = styles.preset(style_id)
    bg = (250, 250, 252)
    if style_id in ('body_white', 'sfx_white', 'title_white'):
        bg = (64, 68, 78)          # 反白样式用深底,才看得出白字
    img = Image.new('RGB', (w, h), bg)
    d = ImageDraw.Draw(img)
    st = styles.resolve({'style': style_id, 'font': font or None})
    kind = (preset or {}).get('kind')
    glyph = '标' if kind == 'title' else ('音' if kind == 'sfx' else '正')
    size = 19
    font_obj = styles.load_font(size, bool(st.get('bold')), bool(st.get('art')), font or None)
    bb = d.textbbox((0, 0), glyph, font=font_obj)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    x = (w - tw) // 2 - bb[0]
    y = (h - th) // 2 - bb[1] - 2
    styles.draw_styled(d, (x, y), glyph, font_obj, st, size)
    photo = ImageTk.PhotoImage(img)
    _STYLE_PHOTO[key] = photo
    return photo


# ---------------- 版本 ----------------
APP_VERSION = 'V1.16.40'

# ---------------- 帮助窗口(程序内渲染,不依赖 .md 文件关联)----------------

def _help_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'HELP.md')


def _render_markdown(txt, text):
    """轻量 Markdown 渲染:标题 / 代码块 / 列表 / 表格 / 粗体(不引入第三方依赖)。"""
    import re
    txt.tag_configure('h1', font=('Microsoft YaHei', 15, 'bold'), spacing1=6, spacing3=4)
    txt.tag_configure('h2', font=('Microsoft YaHei', 12, 'bold'), spacing1=10, spacing3=3)
    txt.tag_configure('h3', font=('Microsoft YaHei', 11, 'bold'), spacing1=8, spacing3=2)
    txt.tag_configure('code', font=('Consolas', 10), background='#f2f2f2', lmargin1=14, lmargin2=14)
    txt.tag_configure('table', font=('Consolas', 10), lmargin1=14, lmargin2=14)
    txt.tag_configure('thead', font=('Consolas', 10, 'bold'), lmargin1=14, lmargin2=14)
    txt.tag_configure('list', lmargin1=10, lmargin2=24)
    txt.tag_configure('quote', lmargin1=14, lmargin2=14, foreground='#555555')
    txt.tag_configure('bold', font=('Microsoft YaHei', 10, 'bold'))
    txt.tag_configure('body', font=('Microsoft YaHei', 10))

    lines = text.split('\n')
    i = 0
    in_code = False
    while i < len(lines):
        line = lines[i]

        # 代码块
        if line.strip().startswith('```'):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            txt.insert('end', line + '\n', 'code')
            i += 1
            continue

        # 表格:连续以 | 开头的行
        if line.strip().startswith('|'):
            block = []
            while i < len(lines) and lines[i].strip().startswith('|'):
                block.append(lines[i].strip())
                i += 1
            rows = []
            for b in block:
                if re.match(r'^\|[\s:\-|]+\|$', b):
                    continue          # 分隔行
                rows.append([c.strip() for c in b.strip('|').split('|')])
            if rows:
                import unicodedata

                def dw(text):
                    return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in text)

                ncol = max(len(r) for r in rows)
                widths = []
                for j in range(ncol):
                    widths.append(max(dw(r[j]) if j < len(r) else 0 for r in rows))
                for ri, r in enumerate(rows):
                    cells = []
                    for j in range(ncol):
                        c = r[j] if j < len(r) else ''
                        c = re.sub(r'\*\*(.+?)\*\*', r'\1', c)   # 表格里也去掉 ** 粗体标记
                        cells.append(c + ' ' * max(0, widths[j] - dw(c)))
                    tag = 'thead' if ri == 0 else 'table'
                    txt.insert('end', ('  '.join(cells)).rstrip() + '\n', tag)
                txt.insert('end', '\n')
            continue

        # 标题
        if line.startswith('# '):
            txt.insert('end', line[2:].strip() + '\n', 'h1')
        elif line.startswith('## '):
            txt.insert('end', line[3:].strip() + '\n', 'h2')
        elif line.startswith('### '):
            txt.insert('end', line[4:].strip() + '\n', 'h3')
        elif line.startswith('> '):
            _insert_with_bold(txt, line[2:] + '\n', 'quote')
        elif re.match(r'^\s*([-*]|\d+\.)\s+', line):
            _insert_with_bold(txt, line + '\n', 'list')
        else:
            _insert_with_bold(txt, line + '\n', 'body')
        i += 1


def _insert_with_bold(txt, line, tag):
    """按 **粗体** 切段插入,自动去掉 ** 标记。"""
    import re
    pos = 0
    for m in re.finditer(r'\*\*(.+?)\*\*', line):
        if m.start() > pos:
            txt.insert('end', line[pos:m.start()], tag)
        txt.insert('end', m.group(1), (tag, 'bold') if tag else 'bold')
        pos = m.end()
    if pos < len(line):
        txt.insert('end', line[pos:], tag)


def _show_help_window(parent):
    """在程序内打开帮助(纯 Tk 渲染)。任何异常都只弹提示,绝不让程序退出。"""
    path = _help_file()
    try:
        text = open(path, encoding='utf-8').read()
    except Exception as e:
        text = '读取帮助文件失败:\n%s\n\n文件位置:%s' % (e, path)

    main_text, _, footer = text.partition('<!--FOOTER-->')
    footer = footer.strip()

    dlg = tk.Toplevel(parent)
    dlg.title('使用说明')
    dlg.geometry('900x700')
    try:
        dlg.transient(parent)
    except Exception:
        pass

    bar = tk.Frame(dlg)
    bar.pack(fill=tk.X, padx=8, pady=(8, 0))
    tk.Button(bar, text='关闭', command=dlg.destroy, width=8).pack(side=tk.RIGHT)
    tk.Label(bar, text='使用说明(流程 / 快捷键 / 双端差异 / 设置 / OCR 兜底)',
             font=('Microsoft YaHei', 9), fg='#666').pack(side=tk.LEFT)

    # 底部灰色注明:固定在窗口底部居中,不占滚动区(随窗口浮动)
    if footer:
        tk.Label(dlg, text=footer, fg='#999999', font=('Microsoft YaHei', 8),
                 justify='center', anchor='center', wraplength=760).pack(
            side=tk.BOTTOM, fill=tk.X, pady=(0, 8))

    frame = tk.Frame(dlg)
    frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
    sb = tk.Scrollbar(frame)
    sb.pack(side=tk.RIGHT, fill=tk.Y)
    # width=1 + expand 跟随窗口宽度;wrap='char' 保证中文长句折行(中文没有空格,wrap='word' 不折)
    txt = tk.Text(frame, width=1, wrap='char', font=('Microsoft YaHei', 10), yscrollcommand=sb.set)
    txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    sb.config(command=txt.yview)

    _render_markdown(txt, main_text)
    txt.config(state='disabled')
    return dlg


# ---------------- 首次使用帮助门禁 ----------------
def _help_ack_workspace_dirs():
    """从设置里取「嵌字工作区」目录(不存在则返回空)。"""
    dirs = []
    try:
        with open(_ui_cfg_file(), encoding='utf-8') as f:
            ws = (json.load(f) or {}).get('workspaceDir') or ''
        ws = str(ws).strip()
        if ws and os.path.isdir(ws):
            dirs.append(ws)
    except Exception:
        pass
    try:
        cwd = os.getcwd()
        if cwd and os.path.isdir(cwd) and cwd not in dirs:
            dirs.append(cwd)
    except Exception:
        pass
    return dirs


def _help_ack_candidates():
    """返回可能写入门禁确认的路径(按优先级)。"""
    out = []
    env = os.environ.get('MANGA_HELP_ACK')
    if env:
        out.append(env)
    # 优先放在「嵌字工作区」里(工作区一定可写;插件/桌面端都可能受限不能写用户目录)
    for wp in _help_ack_workspace_dirs():
        out.append(os.path.join(wp, '.manga-workflow', 'help_ack.json'))
    out.append(os.path.join(os.path.expanduser('~'), '.manga-workflow', 'help_ack.json'))
    try:
        la = os.environ.get('LOCALAPPDATA')
        if la:
            out.append(os.path.join(la, 'manga-workflow', 'help_ack.json'))
    except Exception:
        pass
    try:
        import tempfile
        out.append(os.path.join(tempfile.gettempdir(), 'manga_help_ack.json'))
    except Exception:
        pass
    try:
        out.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'help_ack.json'))
    except Exception:
        pass
    return out


def _help_ack_file():
    """兼容旧调用:返回首选路径。"""
    c = _help_ack_candidates()
    return c[0] if c else ''


def _help_ack_done():
    """是否已完整读过帮助(只要任一候选位置有记录即算)。"""
    for p in _help_ack_candidates():
        try:
            with open(p, encoding='utf-8') as f:
                if json.load(f).get('ack'):
                    return True
        except Exception:
            continue
    return False


def _mark_help_ack():
    """把确认写进第一个可写位置;全部失败时记录到工作区日志便于排查。"""
    data = {'ack': True, 'version': APP_VERSION}
    errs = []
    for p in _help_ack_candidates():
        try:
            d = os.path.dirname(os.path.abspath(p))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(p, 'w', encoding='utf-8') as f:
                json.dump(data, f)
            return p
        except Exception as e:
            errs.append('%s -> %s: %s' % (p, type(e).__name__, e))
    try:
        log = os.path.join(os.getcwd(), 'help_ack_error.log')
        with open(log, 'a', encoding='utf-8') as f:
            f.write('\n'.join(errs) + '\n')
    except Exception:
        pass
    return ''


def first_run_help_gate(parent, on_done=None):
    """首次安装后:必须把帮助拉到最底部才能继续使用。"""
    if os.environ.get('MANGA_SKIP_HELP_GATE') == '1' or _help_ack_done():
        if on_done:
            on_done()
        return None
    path = _help_file()
    try:
        text = open(path, encoding='utf-8').read()
    except Exception as e:
        text = '读取帮助文件失败:\n%s' % e
    main_text, _, footer = text.partition('<!--FOOTER-->')

    dlg = tk.Toplevel(parent)
    dlg.title('首次使用 · 请先读完帮助')
    w, h = 980, 780
    try:
        sw, sh = parent.winfo_screenwidth(), parent.winfo_screenheight()
        dlg.geometry('%dx%d+%d+%d' % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2)))
    except Exception:
        dlg.geometry('%dx%d' % (w, h))
    for fn in ('transient', 'grab_set', 'lift'):
        try:
            getattr(dlg, fn)(parent if fn == 'transient' else None) if fn == 'transient' else getattr(dlg, fn)()
        except Exception:
            pass
    try:
        dlg.protocol('WM_DELETE_WINDOW', lambda: None)  # 不允许关掉绕过
    except Exception:
        pass

    bar = tk.Frame(dlg)
    bar.pack(fill=tk.X, padx=10, pady=(10, 0))
    tk.Label(bar, text='👋 第一次使用:请把下面的帮助**拉到最底部**,然后点「我已读完,开始使用」',
             font=('Microsoft YaHei', 10, 'bold'), fg='#c04000', anchor='w', justify='left').pack(side=tk.LEFT)

    frame = tk.Frame(dlg)
    frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)
    sb = tk.Scrollbar(frame)
    sb.pack(side=tk.RIGHT, fill=tk.Y)
    txt = tk.Text(frame, width=1, wrap='char', font=('Microsoft YaHei', 10), yscrollcommand=sb.set)
    txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    sb.config(command=txt.yview)
    _render_markdown(txt, main_text)
    txt.config(state='disabled')

    # 底部灰色注明:固定在窗口最底部居中,不进正文滚动区
    if footer.strip():
        tk.Label(dlg, text=footer.strip(), fg='#999999', font=('Microsoft YaHei', 8),
                 justify='center', anchor='center', wraplength=900).pack(
            side=tk.BOTTOM, fill=tk.X, pady=(0, 6))

    bottom = tk.Frame(dlg)
    bottom.pack(fill=tk.X, padx=10, pady=(0, 10))
    hint = tk.Label(bottom, text='⬇ 请继续向下滚动到最底部…', fg='#888', font=('Microsoft YaHei', 9))
    hint.pack(side=tk.LEFT)
    btn = tk.Button(bottom, text='我已读完,开始使用', width=18, state='disabled')
    btn.pack(side=tk.RIGHT)

    state = {'ok': False}

    def check():
        if state['ok']:
            return
        try:
            first, last = txt.yview()
            if last >= 0.995:
                state['ok'] = True
                hint.config(text='✅ 已读到最底部,可以开始使用了', fg='#1a7f37')
                btn.config(state='normal')
        except Exception:
            pass
        if not state['ok']:
            dlg.after(300, check)

    def finish():
        _mark_help_ack()
        try:
            dlg.grab_release()
        except Exception:
            pass
        dlg.destroy()
        if on_done:
            on_done()

    btn.config(command=finish)
    for seq in ('<MouseWheel>', '<Button-4>', '<Button-5>', '<KeyRelease>'):
        try:
            txt.bind(seq, lambda e: dlg.after(120, check), add='+')
        except Exception:
            pass
    dlg.after(400, check)
    return dlg



# ---------------- OCR 兜底(视觉引擎)----------------
# mode: off | empty(只补空框) | short(空+极短) | all(全部重读)
_OCR_DEFAULTS = {'mode': 'empty', 'minChars': 1, 'maxPerBook': 30,
                 'shortAuto': True, 'shortMax': 5}
_OCR_MODES = ('off', 'empty', 'short', 'all')
_OCR_MODE_LABELS = [
    ('off', '关闭'),
    ('empty', '仅空框'),
    ('short', '空框 + 极短'),
    ('all', '全部重读'),
]


def _ocr_cfg_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), '_ocr_cfg.json')


def _load_ocr_cfg():
    d = dict(_OCR_DEFAULTS)
    try:
        with open(_ocr_cfg_file(), encoding='utf-8') as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            if loaded.get('mode') in _OCR_MODES:
                d['mode'] = loaded['mode']
            for k in ('minChars', 'maxPerBook', 'shortMax'):
                if isinstance(loaded.get(k), (int, float)):
                    d[k] = int(loaded[k])
            if isinstance(loaded.get('shortAuto'), bool):
                d['shortAuto'] = loaded['shortAuto']
    except Exception:
        pass
    d['minChars'] = max(0, min(20, d['minChars']))
    d['maxPerBook'] = max(1, min(500, d['maxPerBook']))
    d['shortMax'] = max(1, min(20, d.get('shortMax', 5)))
    return d


def _save_ocr_cfg(patch):
    cur = _load_ocr_cfg()
    if patch.get('mode') in _OCR_MODES:
        cur['mode'] = patch['mode']
    for k in ('minChars', 'maxPerBook', 'shortMax'):
        try:
            cur[k] = int(patch.get(k, cur[k]))
        except Exception:
            pass
    if 'shortAuto' in patch:
        cur['shortAuto'] = bool(patch['shortAuto'])
    cur['minChars'] = max(0, min(20, cur['minChars']))
    cur['maxPerBook'] = max(1, min(500, cur['maxPerBook']))
    cur['shortMax'] = max(1, min(20, cur.get('shortMax', 5)))
    try:
        with open(_ocr_cfg_file(), 'w', encoding='utf-8') as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return cur


# ---------------- 成本预估 ----------------

# 官方参考价(元 / 百万 tokens;以 platform.kimi.com/docs/pricing/chat 为准)
_PRICE_PRESETS = {
    'kimi-k3': (20, 100),
    'kimi-k3.1-pro': (13, 52),
}

def _cost_cfg_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), '_cost_cfg.json')


def _load_cost_cfg():
    d = {'priceIn': '', 'priceOut': ''}
    try:
        with open(_cost_cfg_file(), encoding='utf-8') as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            d.update({k: loaded.get(k, d[k]) for k in d})
    except Exception:
        pass
    return d


def _save_cost_cfg(d):
    try:
        with open(_cost_cfg_file(), 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _img_tokens(path_img, long_side=2048):
    """按 28px patch 估算单页输入 token;失败返回 0。"""
    try:
        from PIL import Image
        with Image.open(path_img) as im:
            w, hh = im.size
        sc = min(1.0, long_side / max(w, hh))
        fw, fh = max(1, round(w * sc)), max(1, round(hh * sc))
        return -(-fw // 28) * -(-fh // 28)
    except Exception:
        return 0


def _cost_estimate(book_dir, price_in, price_out, out_tokens=400):
    """返回 dict:pages / inTok / inTokMax / w / h / perPage / total / secPerPage。"""
    pages = 0
    sizes = []
    if book_dir and os.path.isdir(book_dir):
        try:
            files = sorted(f for f in os.listdir(book_dir)
                           if f.lower().endswith(('.webp', '.png', '.jpg', '.jpeg', '.bmp')))
            pages = len(files)
            if files:
                picks = files if len(files) <= 3 else [files[0], files[len(files) // 2], files[-1]]
                from PIL import Image
                for f in picks:
                    try:
                        with Image.open(os.path.join(book_dir, f)) as im:
                            sizes.append(im.size)
                    except Exception:
                        pass
        except Exception:
            pass
    if not sizes:
        sizes = [(1280, 1830)]
    toks = [_img_tokens(os.path.join(book_dir, f)) if False else None for f in []]  # 占位
    toks = []
    for (w, hh) in sizes:
        sc = min(1.0, 2048 / max(w, hh))
        fw, fh = max(1, round(w * sc)), max(1, round(hh * sc))
        toks.append(-(-fw // 28) * -(-fh // 28))
    in_avg = round(sum(toks) / len(toks))
    in_max = max(toks)
    def _num(x):
        try:
            return float(str(x).strip() or 0)
        except Exception:
            return 0.0

    pi = _num(price_in)
    po = _num(price_out)
    per_page = (in_avg * pi + out_tokens * po) / 1e6
    used_pages = pages if pages > 0 else 1
    return {
        'pages': pages,
        'inTok': in_avg,
        'inTokMax': in_max,
        'perPage': per_page,
        'total': per_page * used_pages,
        'usedPages': used_pages,
        'secPerPage': 0.4,
    }


def _cost_text(est, pages_label=True):
    money = (lambda x: '¥%.4f' % x) if est['perPage'] > 0 else (lambda x: '¥0')
    head = ('识图 每页 ≈ %d 输入 tokens(最大 %d)+ 400 输出 → %s/页' %
            (est['inTok'], est['inTokMax'], money(est['perPage'])))
    if pages_label:
        head += ';整本 %d 页 ≈ %s' % (est['usedPages'], money(est['total']))
    tail = ('\n嵌字 本地 GPU ¥0/页 · 约 %.1f 秒/页 · 整本 ≈ %.1f 秒(不花钱)' %
            (est['secPerPage'], est['secPerPage'] * est['usedPages']))
    if est['pages'] == 0:
        head = '(未读取本子,按 1 页 / 1280×1830 估算) ' + head
    return head + tail


def _show_settings(parent, book_dir=None):
    cur = _load_settings()
    dlg = tk.Toplevel(parent)
    dlg.title('设置 · 视觉模型 / API  ' + APP_VERSION)
    dlg.geometry('800x%d' % min(900, int(dlg.winfo_screenheight() * 0.86)))
    dlg.minsize(720, 520)
    dlg.transient(parent)
    tk.Label(dlg, text='视觉模型 / API(识图后端 · OpenAI 兼容)', font=('Microsoft YaHei', 11, 'bold')).pack(anchor='w', padx=12, pady=(12, 2))
    tk.Label(dlg, text='这里控制 DSH 识图用的视觉模型(modlens),改完即替换当前在用的那一家的 API。',
             fg='#666', font=('Microsoft YaHei', 8)).pack(anchor='w', padx=12, pady=(0, 2))
    tk.Label(dlg, text='※ 嵌字工作区请在网页端「设置 → 嵌字工作区」指定;成品输出到工作区的 已完成/ 目录。',
             fg='#cc7a00', font=('Microsoft YaHei', 8), anchor='w').pack(fill=tk.X, padx=12, pady=(0, 6))
    # 当前项目位置(从工作台底部挪到设置里)
    if book_dir:
        try:
            try:
                with open(_ui_cfg_file(), encoding='utf-8') as _f:
                    _ws = str((json.load(_f) or {}).get('workspaceDir') or '')
            except Exception:
                _ws = ''
            _data = os.environ.get('MANGA_DATA_DIR') or book_dir
            _name = os.path.basename(os.path.normpath(book_dir))
            _lines = ['项目:' + _name, '数据:' + _data]
            if _ws:
                _lines.append('成品:' + os.path.join(_ws, '已完成', _name))
            def _short(p, n=62):
                p = str(p or '')
                return p if len(p) <= n else (p[:20] + '…' + p[-(n - 21):])
            for _ln in _lines:
                tk.Label(dlg, text=_short(_ln), fg='#555', font=('Microsoft YaHei', 8),
                         anchor='w').pack(fill=tk.X, padx=12)
            tk.Frame(dlg, height=4).pack(fill=tk.X)
        except Exception:
            pass
    # 内容区做成可滚动:设置项越来越多,固定高度会把下半截(嵌字擦除/缓存/依赖)裁掉
    _wrap = tk.Frame(dlg)
    _wrap.pack(fill=tk.BOTH, expand=True)
    _cv = tk.Canvas(_wrap, highlightthickness=0)
    _sb = tk.Scrollbar(_wrap, orient='vertical', command=_cv.yview)
    _cv.configure(yscrollcommand=_sb.set)
    _sb.pack(side=tk.RIGHT, fill=tk.Y)
    _cv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    frm = tk.Frame(_cv)
    _win = _cv.create_window((0, 0), window=frm, anchor='nw')

    _last_region = [None]

    def _sync_region(_e=None):
        # 只算滚动范围;尺寸没变就不写,避免「写 scrollregion → 触发重绘 → 再算」的高频循环
        try:
            reg = (0, 0, frm.winfo_reqwidth(), frm.winfo_reqheight())
            if _last_region[0] != reg:
                _last_region[0] = reg
                _cv.configure(scrollregion=reg)
        except Exception:
            pass

    def _on_wheel(e):
        try:
            _cv.yview_scroll(-1 if getattr(e, 'delta', 0) > 0 else 1, 'units')
            return 'break'
        except Exception:
            return None

    def _bg(fn, done):
        # 桥调用(HTTP)放后台线程,避免 Tk 主线程被网络阻塞 → 整个设置窗口假死
        import threading

        def _run():
            try:
                r = fn()
            except Exception as exc:
                r = ('__ERR__', str(exc))
            try:
                dlg.after(0, lambda: done(r))
            except Exception:
                pass

        try:
            threading.Thread(target=_run, daemon=True).start()
        except Exception:
            pass

    # 不再监听 <Configure>:画布滚动时内嵌窗口会因「位置变化」也收到 Configure,
    # 再回写 scrollregion 就形成「滚一格 → 重排 → 再滚」的自激循环(滚轮卡死的真凶)。
    # 内容在构建完成后尺寸就固定,定时补算几次足够。
    dlg.bind('<MouseWheel>', _on_wheel)
    dlg.after(300, _sync_region)
    dlg.after(1200, _sync_region)

    def add_row(label, value, show=None):
        fr = tk.Frame(frm)
        fr.pack(fill=tk.X, pady=3)
        tk.Label(fr, text=label, width=10, anchor='w').pack(side=tk.LEFT)
        e = tk.Entry(fr, show=show) if show else tk.Entry(fr)
        e.pack(side=tk.LEFT, fill=tk.X, expand=True)
        e.insert(0, value)
        return e

    e_model = add_row('模型名', cur['model'])
    e_base = add_row('API Base', cur['apiBase'])
    e_key = add_row('API Key', '', show='*')
    hint = ('已设置:' + _mask_key(cur['apiKey']) + ',留空表示不修改') if cur['apiKey'] else '尚未设置 API Key'
    tk.Label(frm, text=hint, fg='#777', font=('Microsoft YaHei', 8), anchor='w').pack(fill=tk.X, pady=(0, 4))

    # 界面选项
    _ui = _load_ui_cfg()
    v_remember = tk.BooleanVar(value=bool(_ui.get('rememberPathDesktop', True)))
    v_sidebar = tk.BooleanVar(value=bool(_ui.get('sidebarEnabled', True)))
    v_banner = tk.BooleanVar(value=bool(_ui.get('bannerEnabled', True)))
    uf = tk.Frame(frm)
    uf.pack(fill=tk.X, pady=(4, 0))
    tk.Label(uf, text='界面选项', width=10, anchor='w').pack(side=tk.LEFT)
    tk.Checkbutton(uf, text='记住上次路径(本端)', variable=v_remember).pack(side=tk.LEFT)
    tk.Checkbutton(uf, text='显示 DSH 侧边栏(双端共享)', variable=v_sidebar).pack(side=tk.LEFT, padx=(12, 0))
    tk.Label(uf, text='关闭后侧边栏隐藏', fg='#cc7a00', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(6, 0))
    uf2 = tk.Frame(frm)
    uf2.pack(fill=tk.X, pady=(2, 0))
    tk.Label(uf2, text='', width=10).pack(side=tk.LEFT)
    tk.Checkbutton(uf2, text='启动提示弹窗(双端共享,仅网页端显示)', variable=v_banner).pack(side=tk.LEFT)
    # 擦除相关(是否抹除原字 / 用不用 GPU / 覆盖不覆盖)已移到主界面「原文处理」,
    # 这里不再重复设置,避免两处冲突。
    # 缓存 / 模型管理(走 DSH 桥,与网页端同一套接口)
    cf = tk.Frame(frm)
    cf.pack(fill=tk.X, pady=(6, 0))
    tk.Label(cf, text='缓存/模型', width=10, anchor='w').pack(side=tk.LEFT)
    cache_msg = tk.Label(cf, text='', fg='#666', font=('Microsoft YaHei', 8), anchor='w')

    def _cache_msg(t, color='#666'):
        cache_msg.config(text=t, fg=color)

    def do_clear_cache():
        ok, d = _bridge_call('/manga-desk/cache/info')
        if not ok:
            _cache_msg('清理失败:' + str(d), '#cc0000'); return
        keys = [it['key'] for it in (d.get('items') or []) if it.get('kind') == 'cache']
        if not keys:
            _cache_msg('没有可清理的缓存', '#666'); return
        ok, r = _bridge_call('/manga-desk/cache/clear', {'keys': keys}, timeout=120)
        _cache_msg(('已清理缓存,释放 %s MB' % r.get('freedMB')) if ok else ('清理失败:' + str(r)),
                   '#2a7a2a' if ok else '#cc0000')

    def do_models():
        # 模型/缓存逐项删除:与网页端同一套接口(cache/info + cache/delete)
        win = tk.Toplevel(dlg)
        win.title('模型与缓存 — 勾选删除')
        win.geometry('780x540')
        win.transient(dlg)
        tip = tk.Label(win, text='多选要删除的项(按住 Ctrl 点选),删除后需要重新下载才能再用',
                       fg='#666', font=('Microsoft YaHei', 9), anchor='w')
        tip.pack(fill=tk.X, padx=10, pady=(8, 2))
        wrap = tk.Frame(win)
        wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        sb = tk.Scrollbar(wrap)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        box = tk.Listbox(wrap, selectmode=tk.EXTENDED, font=('Consolas', 9),
                         activestyle='none', yscrollcommand=sb.set)
        box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.config(command=box.yview)
        info = tk.Label(win, text='读取中…', fg='#666', anchor='w', font=('Microsoft YaHei', 9))
        info.pack(fill=tk.X, padx=10, pady=(2, 0))
        rows = []  # 与列表行一一对应的路径

        def render(d):
            box.delete(0, tk.END)
            del rows[:]
            for it in ((d or {}).get('items') or []):
                box.insert(tk.END, '[全部] %s    %s MB' % (it.get('label') or it.get('key'), it.get('sizeMB')))
                rows.append(it.get('dir'))
                for ch in (it.get('children') or []):
                    nm = ch.get('name') or os.path.basename(str(ch.get('path') or ''))
                    box.insert(tk.END, '        └ %s    %s MB' % (nm, ch.get('sizeMB')))
                    rows.append(ch.get('path'))
            if not rows:
                box.insert(tk.END, '(没有可删除的缓存或模型)')
            info.config(text='共 %d 项,合计 %s MB' % (len(rows), (d or {}).get('totalMB', '?')), fg='#666')

        def load():
            d, err = _bridge_json('/manga-desk/cache/info', timeout=180)
            def done():
                if d is None:
                    info.config(text='读取失败:' + str(err)[:60], fg='#cc0000')
                else:
                    render(d)
            win.after(0, done)

        def reload_async():
            info.config(text='读取中…', fg='#666')
            threading.Thread(target=load, daemon=True).start()

        def size_of(idx):
            try:
                return float(box.get(idx).rsplit(' ', 2)[-2])
            except Exception:
                return 0.0

        def do_del():
            sel = list(box.curselection())
            paths = [rows[i] for i in sel if i < len(rows)]
            if not paths:
                info.config(text='先选中要删除的项(按住 Ctrl 可多选)', fg='#cc7700')
                return
            total = sum(size_of(i) for i in sel)
            preview = '\n'.join(paths[:6]) + ('\n…以及另外 %d 项' % (len(paths) - 6) if len(paths) > 6 else '')
            if not messagebox.askyesno('确认删除',
                                       '将删除 %d 项,约 %.1f MB:\n\n%s\n\n删掉后需要重新下载才能再用。'
                                       % (len(paths), total, preview),
                                       parent=win, default='no'):
                return
            info.config(text='删除中…', fg='#666')

            def run():
                d, err = _bridge_json('/manga-desk/cache/delete', {'paths': paths}, timeout=600)

                def done():
                    if d is None:
                        info.config(text='删除失败:' + str(err)[:60], fg='#cc0000')
                    else:
                        info.config(text='已释放 %s MB' % d.get('freedMB'), fg='#2a7a2a')
                        reload_async()
                win.after(0, done)
            threading.Thread(target=run, daemon=True).start()

        btns = tk.Frame(win)
        btns.pack(fill=tk.X, padx=10, pady=(4, 8))
        tk.Button(btns, text='删除选中', command=do_del).pack(side=tk.LEFT)
        tk.Button(btns, text='全选', command=lambda: (box.selection_set(0, tk.END))).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text='清空选择', command=lambda: box.selection_clear(0, tk.END)).pack(side=tk.LEFT)
        tk.Button(btns, text='刷新', command=reload_async).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text='关闭', command=win.destroy).pack(side=tk.RIGHT)
        reload_async()

    tk.Button(cf, text='模型列表', command=do_models).pack(side=tk.LEFT, padx=(0, 6))
    # 版本 / 一键装(与网页端同一套接口:update/check → update/download → plugin/install)
    vf = tk.Frame(frm)
    vf.pack(fill=tk.X, pady=(4, 0))
    tk.Label(vf, text='版本', width=10, anchor='w').pack(side=tk.LEFT)
    ver_msg = tk.Label(vf, text='', fg='#666', font=('Microsoft YaHei', 8), anchor='w')

    def do_versions():
        win = tk.Toplevel(dlg)
        win.title('插件版本 — 下载 / 一键装')
        win.geometry('820x560')
        win.transient(dlg)
        tip = tk.Label(win, text='选中一个版本后点「下载」或「一键装」;一键装会直接替换当前插件(切页面不中断)',
                       fg='#666', font=('Microsoft YaHei', 9), anchor='w')
        tip.pack(fill=tk.X, padx=10, pady=(8, 2))
        wrap = tk.Frame(win)
        wrap.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        sb = tk.Scrollbar(wrap)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        box = tk.Listbox(wrap, selectmode=tk.BROWSE, font=('Consolas', 9),
                         activestyle='none', yscrollcommand=sb.set)
        box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.config(command=box.yview)
        info = tk.Label(win, text='点「检查更新」读取版本列表', fg='#666', anchor='w',
                        font=('Microsoft YaHei', 9), wraplength=780, justify='left')
        info.pack(fill=tk.X, padx=10, pady=(2, 0))
        releases = []
        cur = {}

        def render(d):
            box.delete(0, tk.END)
            del releases[:]
            cur.clear()
            cur.update({'current': d.get('current') or ''})
            for r in (d.get('releases') or []):
                a = r.get('asset') or {}
                size = ''
                try:
                    size = '%.0f KB' % (float(a.get('size') or 0) / 1024)
                except Exception:
                    pass
                mark = '  ←当前' if str(r.get('version')) == str(d.get('current')) else ''
                box.insert(tk.END, 'v%-9s %s  %-10s %s%s' % (
                    r.get('version'), '测试' if r.get('prerelease') else '稳定',
                    str(r.get('publishedAt') or '')[:10], size, mark))
                releases.append(r)
            if not releases:
                box.insert(tk.END, '(没读到版本列表,检查网络后重试)')
            info.config(text='当前版本 %s · 最新稳定 %s · 最新测试 %s · %s' % (
                d.get('current') or '?',
                ((d.get('stable') or {}).get('version') or '无'),
                ((d.get('latest') or {}).get('version') or '无'),
                '有更新可用' if d.get('status') == 'update' else '已是最新'),
                fg='#666')

        def check(force=False):
            info.config(text='正在检查…', fg='#666')
            url = '/manga-desk/update/check' + ('?force=1' if force else '')
            def run():
                d, err = _bridge_json(url, timeout=90)
                def done():
                    if d is None:
                        info.config(text='检查失败:' + str(err)[:80], fg='#cc0000')
                    elif not d.get('ok'):
                        info.config(text='检查失败:' + str(d.get('error'))[:80], fg='#cc0000')
                    else:
                        render(d)
                win.after(0, done)
            threading.Thread(target=run, daemon=True).start()

        def _pick():
            i = box.curselection()
            if not i or i[0] >= len(releases):
                info.config(text='先在列表里选中一个版本', fg='#cc7700')
                return None
            rel = releases[i[0]]
            a = rel.get('asset') or {}
            if not a.get('url') or not a.get('name'):
                info.config(text='这个版本没有安装包附件', fg='#cc0000')
                return None
            return rel, a

        def do_download():
            got = _pick()
            if not got:
                return
            rel, a = got
            info.config(text='下载中…(直连 + 镜像同时试,最长 40 秒)', fg='#666')
            def run():
                d, err = _bridge_json('/manga-desk/update/download',
                                      {'url': a['url'], 'name': a['name']}, timeout=600)
                def done():
                    if d is None:
                        info.config(text='下载失败:' + str(err)[:80], fg='#cc0000')
                    elif not d.get('ok'):
                        info.config(text='下载失败:' + str(d.get('error'))[:80], fg='#cc0000')
                    else:
                        info.config(text='已下载到 %s (%.1f MB)%s' % (
                            d.get('file'), float(d.get('size') or 0) / 1048576,
                            ' [用的是缓存]' if d.get('cached') else ''), fg='#2a7a2a')
                win.after(0, done)
            threading.Thread(target=run, daemon=True).start()

        def do_install():
            got = _pick()
            if not got:
                return
            rel, a = got
            ver = rel.get('version')
            if not messagebox.askyesno('确认安装',
                                       '把插件换成 v%s(%s)?\n\n装完网页端刷新一下就能用;\n'
                                       '如果面板要求重启 DSH,照它说的做。' % (ver, '测试版' if rel.get('prerelease') else '稳定版'),
                                       parent=win, default='no'):
                return
            info.config(text='准备下载…', fg='#666')
            def run_dl():
                d, err = _bridge_json('/manga-desk/update/download',
                                      {'url': a['url'], 'name': a['name']}, timeout=600)
                win.after(0, lambda: after_dl(d, err))
            threading.Thread(target=run_dl, daemon=True).start()

        def after_dl(d, err):
            if d is None or not d.get('ok'):
                info.config(text='下载失败:' + str((d or {}).get('error') or err)[:80], fg='#cc0000')
                return
            f = d.get('file')
            info.config(text='安装中…(切走这个窗口也不会中断)', fg='#666')
            def run_in():
                d2, err2 = _bridge_json('/manga-desk/plugin/install', {'file': f}, timeout=90)
                win.after(0, lambda: after_in(d2, err2))
            threading.Thread(target=run_in, daemon=True).start()

        def after_in(d2, err2):
            if d2 is None:
                info.config(text='安装请求失败:' + str(err2)[:80], fg='#cc0000'); return
            if not d2.get('ok'):
                info.config(text='不能一键装:' + str(d2.get('error'))[:90], fg='#cc0000'); return
            poll(0)

        def poll(n):
            def run():
                d, err = _bridge_json('/manga-desk/plugin/install-status', timeout=40)
                win.after(0, lambda: step(d, err, n))
            threading.Thread(target=run, daemon=True).start()

        def step(d, err, n):
            st = (d or {}).get('state') or {}
            log = str(st.get('log') or '')
            last = log.splitlines()[-1] if log else '安装中…'
            info.config(text=last[:110], fg='#666')
            if st.get('status') in ('done', 'failed'):
                ok = st.get('status') == 'done'
                info.config(text=(('安装完成:%s' % (st.get('application') or '')) if ok else '安装失败')
                            + (('  版本 %s' % st.get('version')) if st.get('version') else '')
                            + ('  请刷新网页端面板' if ok else ''), fg='#2a7a2a' if ok else '#cc0000')
                return
            if n < 120:
                win.after(1500, lambda: poll(n + 1))

        btns = tk.Frame(win)
        btns.pack(fill=tk.X, padx=10, pady=(4, 8))
        tk.Button(btns, text='检查更新', command=lambda: check(True)).pack(side=tk.LEFT)
        tk.Button(btns, text='下载所选', command=do_download).pack(side=tk.LEFT, padx=6)
        tk.Button(btns, text='一键装所选', command=do_install).pack(side=tk.LEFT)
        tk.Button(btns, text='关闭', command=win.destroy).pack(side=tk.RIGHT)
        check(False)

    tk.Button(vf, text='版本 / 一键装', command=do_versions).pack(side=tk.LEFT, padx=(0, 6))
    ver_msg.pack(side=tk.LEFT, padx=8)

    tk.Button(cf, text='清理缓存', command=do_clear_cache).pack(side=tk.LEFT, padx=(0, 6))
    cache_msg.pack(side=tk.LEFT, padx=8)

    # Python 环境 / 依赖(与网页端共用同一套桥接口:切环境、装依赖)
    pyf = tk.Frame(frm)
    pyf.pack(fill=tk.X, pady=(4, 0))
    tk.Label(pyf, text='Python', width=10, anchor='w').pack(side=tk.LEFT)
    py_msg = tk.Label(pyf, text='读取中…', fg='#666', font=('Microsoft YaHei', 8), anchor='w')

    def _py_msg(t, color='#666'):
        try:
            py_msg.config(text=t, fg=color)
        except Exception:
            pass

    def _env_list_raw():
        # 纯数据函数:不碰界面(会被后台线程调用)
        ok, d = _bridge_call('/manga-desk/env/list')
        if not ok:
            return None, str(d)
        return list((d or {}).get('envs') or []), ''

    def _refresh_py():
        _py_msg('读取中…')

        def _work():
            envs, err = _env_list_raw()
            if envs is None:
                return ('E', err)
            act = next((e for e in envs if e.get('active')), None)
            st, serr = _bridge_json('/manga-desk/setup/status')
            return ('D', act, st is not None, (st if st is not None else serr))

        def _done(r):
            if not r:
                return
            if r[0] == 'E':
                _py_msg('读取失败:' + str(r[1])[:60], '#cc0000')
                return
            _, act, ok2, st = r
            if not ok2:
                _py_msg('当前 %s · 依赖检查失败:%s' % ((act or {}).get('version') or '?', str(st)[:40]), '#cc7700')
                return
            miss = None
            if ok2 and isinstance(st, dict):
                miss = st.get('missingCount')
                if miss is None:
                    deps = st.get('deps')
                    if isinstance(deps, list):
                        miss = sum(1 for d in deps if isinstance(d, dict) and d.get('ok') is False)
                    elif isinstance(deps, dict):
                        miss = sum(1 for v in deps.values() if isinstance(v, dict) and v.get('ok') is False)
            # 1.16.37:「翻译桥没起来」以前只能从别处猜,现在 setup/status 会带 bridge 字段
            extra = ''
            if isinstance(st, dict):
                br = st.get('bridge')
                if isinstance(br, dict) and not br.get('ok'):
                    extra = ' · 翻译桥未起:%s' % str(br.get('error') or '?')[:30]
            if act:
                ver = act.get('version') or '?'
                if miss is None:
                    _py_msg('当前 %s · 依赖状态读不到(重启 DSH 后再看)%s' % (ver, extra), '#cc7700')
                else:
                    _py_msg('当前 %s · 缺 %s 个依赖%s' % (ver, miss, extra),
                            '#2a7a2a' if int(miss) == 0 else '#cc7700')
            else:
                _py_msg('未找到 Python 环境', '#cc7700')

        _bg(_work, _done)

    def do_pick_env():
        _py_msg('读取环境列表…')
        _bg(_env_list_raw, _pick_env_ui)

    def _pick_env_ui(res):
        envs, err = (res or (None, '未知错误'))
        if envs is None:
            _py_msg('读取失败:' + str(err)[:60], '#cc0000')
            return
        if not envs:
            _py_msg('没有可选环境', '#cc7700')
            return
        w = tk.Toplevel(dlg)
        w.title('选择 Python 环境')
        w.transient(dlg)
        w.geometry('740x%d' % min(380, 80 + 32 * len(envs)))
        tk.Label(w, text='依赖不通用:换环境后要在这个环境里重新装依赖。', fg='#666',
                 font=('Microsoft YaHei', 8)).pack(anchor='w', padx=10, pady=(8, 4))
        for e in envs:
            row = tk.Frame(w)
            row.pack(fill=tk.X, padx=10, pady=2)
            tk.Label(row, text=('● 在用' if e.get('active') else '○'), width=6, anchor='w').pack(side=tk.LEFT)
            tk.Label(row, text='%s · %s MB' % (e.get('version') or '?', e.get('sizeMB') or 0),
                     width=16, anchor='w').pack(side=tk.LEFT)
            tk.Label(row, text=(e.get('dir') or ''), anchor='w', fg='#555',
                     font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, fill=tk.X, expand=True)
            if not e.get('active'):
                def _use(d=e.get('dir'), win=w):
                    ok, r = _bridge_call('/manga-desk/env/use', {'dir': d})
                    _py_msg(('已切换: ' + str((r or {}).get('envDir'))[:40]) if ok else ('切换失败:' + str(r)[:40]),
                            '#2a7a2a' if ok else '#cc0000')
                    try:
                        win.destroy()
                    except Exception:
                        pass
                    _refresh_py()
                tk.Button(row, text='切换', command=_use).pack(side=tk.LEFT, padx=4)

    def do_install_deps():
        _py_msg('检查环境…')

        def _start():
            st, serr = _bridge_json('/manga-desk/setup/status')
            if st is None:
                return ('E', '读取环境失败:' + str(serr)[:50])
            py = (st or {}).get('python') or {}
            if not py.get('ok'):
                return ('E', '没找到可用的 Python,先点「切换环境」或在网页端设置里选一个')
            ok2, r = _bridge_call('/manga-desk/setup/install', {'tier': 'base'}, timeout=30)
            jid = (r or {}).get('jobId') if ok2 else None
            if not jid:
                return ('E', '启动安装失败:' + str(r)[:60])
            return ('J', jid)

        def _started(res):
            if not res:
                return
            if res[0] == 'E':
                _py_msg(res[1], '#cc0000')
                return
            jid = res[1]
            _py_msg('安装中…(可能几分钟;日志在 ~/.manga-workflow)')

            def _ask(n=0):
                if n > 900:
                    return
                _bg(lambda: _bridge_call('/manga-desk/job?id=' + str(jid)), lambda r: _tick(r, n))

            def _tick(r, n):
                okj, j = (r if isinstance(r, tuple) else (False, r))
                if okj and isinstance(j, dict) and j.get('status') != 'running':
                    code = j.get('code')
                    _py_msg('安装结束(exit=%s),点「刷新」看依赖是否齐全' % code,
                            '#2a7a2a' if code == 0 else '#cc0000')
                    return
                try:
                    dlg.after(2000, lambda: _ask(n + 1))
                except Exception:
                    pass

            try:
                dlg.after(2000, lambda: _ask(0))
            except Exception:
                pass

        _bg(_start, _started)

    tk.Button(pyf, text='切换环境', command=do_pick_env).pack(side=tk.LEFT, padx=(0, 6))
    tk.Button(pyf, text='装基础依赖', command=do_install_deps).pack(side=tk.LEFT, padx=(0, 6))
    py_msg.pack(side=tk.LEFT, padx=8)
    dlg.after(200, _refresh_py)

    out = tk.Label(dlg, text='', fg='#333', font=('Microsoft YaHei', 9), wraplength=600, justify='left', anchor='w')
    out.pack(fill=tk.X, padx=12, pady=(8, 0))

    PRESETS = [
        ('月之暗面', 'https://api.moonshot.cn/v1', 'kimi-k3'),
        ('通义千问VL', 'https://dashscope.aliyuncs.com/compatible-mode/v1', 'qwen-vl-max'),
        ('智谱GLM-4V', 'https://open.bigmodel.cn/api/paas/v4', 'glm-4v-plus'),
        ('OpenAI', 'https://api.openai.com/v1', 'gpt-4o-mini'),
    ]

    def apply_preset(base, model):
        e_model.delete(0, tk.END)
        e_model.insert(0, model)
        e_base.delete(0, tk.END)
        e_base.insert(0, base)
        out.config(text='已填入预设,记得粘贴对应的 API Key 再保存', fg='#333')

    pf = tk.Frame(frm)
    pf.pack(fill=tk.X, pady=(2, 2))
    tk.Label(pf, text='快速预设', width=10, anchor='w').pack(side=tk.LEFT)
    for name, base, model in PRESETS:
        tk.Button(pf, text=name, command=lambda b=base, m=model: apply_preset(b, m)).pack(side=tk.LEFT, padx=3)

    def collect():
        return {
            'model': e_model.get().strip(),
            'apiBase': e_base.get().strip(),
            'apiKey': e_key.get().strip() or cur['apiKey'],
        }

    def do_save():
        # 界面选项先存(不依赖视觉字段)
        try:
            _save_ui_cfg({
                'rememberPathDesktop': bool(v_remember.get()),
                'sidebarEnabled': bool(v_sidebar.get()),
                'bannerEnabled': bool(v_banner.get()),
                # 擦除三项(是否抹除/GPU/覆盖)改由工作区「原文处理」+「记忆使用」控制
            })
            _save_cost_cfg({'priceIn': e_pin.get().strip(), 'priceOut': e_pout.get().strip()})
            _save_ocr_cfg({
                'mode': v_ocmode.get(),
                'minChars': e_minchars.get().strip(),
                'maxPerBook': e_maxboxes.get().strip(),
                'shortAuto': bool(v_shortauto.get()),
                'shortMax': e_shortmax.get().strip(),
            })
        except Exception as e:
            out.config(text='界面选项保存失败:' + str(e), fg='#cc0000')
            return
        v = collect()
        if not v['model'] or not v['apiBase']:
            out.config(text='界面选项已保存;模型名和 API Base 不能为空', fg='#cc0000')
            return
        try:
            _save_settings(v)
        except Exception as e:
            out.config(text='界面选项已保存;视觉模型保存失败:' + str(e), fg='#cc0000')
            return
        cur['apiKey'] = v['apiKey']
        e_key.delete(0, tk.END)
        out.config(text='已保存 ✅(界面选项 + 视觉模型)  配置文件:' + _ui_cfg_file(), fg='#2a7a2a')

    def do_test():
        v = collect()
        out.config(text='正在测试连接…', fg='#333')
        dlg.update_idletasks()
        ok, msg = _test_vision_api(v['model'], v['apiBase'], v['apiKey'])
        out.config(text=msg, fg='#2a7a2a' if ok else '#cc0000')

    def do_vision_test():
        v = collect()
        out.config(text='正在发一张测试图给模型识别…', fg='#333')
        dlg.update_idletasks()
        ok, msg = _test_vision_chat(v['model'], v['apiBase'], v['apiKey'])
        out.config(text=msg, fg='#2a7a2a' if ok else '#cc0000')

    # OCR 兜底
    _oc = _load_ocr_cfg()
    v_ocmode = tk.StringVar(value=_oc['mode'])
    of = tk.Frame(frm)
    of.pack(fill=tk.X, pady=(6, 0))
    tk.Label(of, text='OCR 兜底', width=10, anchor='w').pack(side=tk.LEFT)
    tk.Label(of, text='空/极短时用视觉引擎重读:', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT)
    for val, lab in _OCR_MODE_LABELS:
        tk.Radiobutton(of, text=lab, variable=v_ocmode, value=val,
                       font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(4, 0))
    of2 = tk.Frame(frm)
    of2.pack(fill=tk.X, pady=(2, 0))
    tk.Label(of2, text='', width=10).pack(side=tk.LEFT)
    tk.Label(of2, text='极短阈值(有效字数<)', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT)
    e_minchars = tk.Entry(of2, width=4)
    e_minchars.pack(side=tk.LEFT)
    e_minchars.insert(0, str(_oc['minChars']))
    tk.Label(of2, text='每本最多兜底', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(8, 0))
    e_maxboxes = tk.Entry(of2, width=5)
    e_maxboxes.pack(side=tk.LEFT)
    e_maxboxes.insert(0, str(_oc['maxPerBook']))
    tk.Label(of2, text='框(控制花费;每框约 ¥0.01~0.09)', fg='#777',
             font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(4, 0))
    of3 = tk.Frame(frm)
    of3.pack(fill=tk.X, pady=(2, 0))
    tk.Label(of3, text='', width=10).pack(side=tk.LEFT)
    v_shortauto = tk.BooleanVar(value=bool(_oc.get('shortAuto', True)))
    tk.Checkbutton(of3, text='≤%d 字的短句也自动兜底(推荐)' % int(_oc.get('shortMax', 5)),
                   variable=v_shortauto, font=('Microsoft YaHei', 8)).pack(side=tk.LEFT)
    e_shortmax = tk.Entry(of3, width=4)
    e_shortmax.pack(side=tk.LEFT, padx=(6, 0))
    e_shortmax.insert(0, str(_oc.get('shortMax', 5)))
    tk.Label(of3, text='字以内', fg='#777',
             font=('Microsoft YaHei', 8)).pack(side=tk.LEFT)

    # 成本预估
    cf = tk.Frame(frm)
    cf.pack(fill=tk.X, pady=(8, 0))
    tk.Label(cf, text='成本预估', width=10, anchor='w').pack(side=tk.LEFT)
    _cc = _load_cost_cfg()
    tk.Label(cf, text='输入单价', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT)
    e_pin = tk.Entry(cf, width=8)
    e_pin.pack(side=tk.LEFT)
    e_pin.insert(0, str(_cc.get('priceIn') or ''))
    tk.Label(cf, text='输出单价', font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(8, 0))
    e_pout = tk.Entry(cf, width=8)
    e_pout.pack(side=tk.LEFT)
    e_pout.insert(0, str(_cc.get('priceOut') or ''))
    tk.Label(cf, text='元/百万 tokens(留空=免费)', fg='#777',
             font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(6, 0))

    def fill_official_price():
        pm = _PRICE_PRESETS.get(e_model.get().strip())
        if not pm:
            out.config(text='当前模型没有内置参考价,请到官网查询后手填', fg='#cc0000')
            return
        e_pin.delete(0, tk.END); e_pin.insert(0, str(pm[0]))
        e_pout.delete(0, tk.END); e_pout.insert(0, str(pm[1]))
        recalc_cost()
        out.config(text='已填入 %s 官方参考价:%d / %d 元每百万 tokens' % (e_model.get().strip(), pm[0], pm[1]),
                   fg='#2a7a2a')

    tk.Button(cf, text='填入官方价', command=fill_official_price).pack(side=tk.LEFT, padx=(6, 0))

    cost_lbl = tk.Label(dlg, text='', fg='#333', font=('Microsoft YaHei', 8),
                        anchor='w', justify='left', wraplength=640)
    cost_lbl.pack(fill=tk.X, padx=12, pady=(2, 0))

    def recalc_cost(*_a):
        try:
            est = _cost_estimate(book_dir, e_pin.get().strip(), e_pout.get().strip())
            cost_lbl.config(text=_cost_text(est))
        except Exception as e:
            cost_lbl.config(text='成本估算失败: %s' % e)

    e_pin.bind('<KeyRelease>', recalc_cost)
    e_pout.bind('<KeyRelease>', recalc_cost)
    recalc_cost()

    bf = tk.Frame(dlg)
    bf.pack(pady=10)
    tk.Button(bf, text='保存', command=do_save, width=10).pack(side=tk.LEFT, padx=6)
    tk.Button(bf, text='测试连接', command=do_test, width=10).pack(side=tk.LEFT, padx=6)
    tk.Button(bf, text='测试识图', command=lambda: do_vision_test(), width=10).pack(side=tk.LEFT, padx=6)
    tk.Button(bf, text='关闭', command=dlg.destroy, width=10).pack(side=tk.LEFT, padx=6)
    tk.Label(dlg, text='侧边栏开关双端共享(网页端刷新后生效);记忆路径开关两端各自独立。',
             fg='#888', font=('Microsoft YaHei', 8)).pack(anchor='w', padx=12)
    tk.Label(dlg, text='「测试连接」只验证 API 通不通;「测试识图」会真发一张图,验证模型会不会看图。',
             fg='#888', font=('Microsoft YaHei', 8)).pack(anchor='w', padx=12)
    tk.Label(dlg, text='写入 ~/.modlens/config.json 的 providers.openai;桌面版与网页版改的是同一个文件。',
             fg='#888', font=('Microsoft YaHei', 8)).pack(anchor='w', padx=12)
    tk.Label(dlg, text=APP_VERSION + ' · 本软件完全由 AI(DeepSeek Harness Agent)生成与编写。作者:YiDaWuYi',
             fg='#999999', font=('Microsoft YaHei', 8)).pack(side=tk.BOTTOM, pady=(0, 10))
    # 按内容自动定高,避免底部按钮/说明被窗口裁掉(最大不超过 940)
    dlg.update_idletasks()
    dlg.geometry('760x%d' % max(560, min(940, dlg.winfo_reqheight())))
    e_model.focus_set()
    dlg.bind('<Escape>', lambda e: dlg.destroy())


def show_home():
    """启动主页:拖入文件夹 / 粘贴路径 / 浏览选择。"""
    has_dnd = False
    try:
        from tkinterdnd2 import TkinterDnD, DND_FILES
        root = TkinterDnD.Tk()
        has_dnd = True
    except Exception:
        root = tk.Tk()
    root.title("漫画汉化工具 · 主页 " + APP_VERSION)
    _apply_window_icon(root)
    root.geometry("680x430")
    root.resizable(False, False)

    tk.Label(root, text="漫画汉化工具", font=("Microsoft YaHei", 20, "bold")).pack(pady=(30, 8))
    tip = "把漫画文件夹直接拖进本窗口,或粘贴路径 / 点「浏览」"
    tk.Label(root, text=tip, font=("Microsoft YaHei", 10), fg="#555").pack()
    tk.Label(root, text="⚠ 首次使用建议先看完《帮助》手册(点下方「帮助」)—— 流程 / 快捷键 / OCR 兜底 都在里面",
             font=("Microsoft YaHei", 9), fg="#b26a00").pack(pady=(6, 0))
    var = tk.StringVar(value=_load_last())   # 自动填入上次工作目录
    entry = tk.Entry(root, textvariable=var, width=66, font=("Microsoft YaHei", 11))
    entry.pack(pady=14)
    entry.focus_set()

    if has_dnd:
        def on_drop(e):
            p = e.data.strip()
            # 处理 {C:\path with spaces} 或 {"C:\..."}
            if p.startswith('{') and p.endswith('}'):
                p = p[1:-1]
            p = p.strip().strip('"').strip("'")
            # 如果拖进来的是图片文件,取所在文件夹
            if os.path.isfile(p):
                p = os.path.dirname(p)
            var.set(p)
        try:
            root.drop_target_register(DND_FILES)
            root.dnd_bind('<<Drop>>', on_drop)
        except Exception:
            pass

    def browse():
        d = filedialog.askdirectory(title="选择漫画图片文件夹")
        if d:
            var.set(d)

    def start():
        d = var.get().strip().strip('"').strip("'")
        if not d:
            messagebox.showwarning("提示", "请先拖入、粘贴或选择文件夹路径")
            return
        if not os.path.isdir(d):
            messagebox.showerror("错误", f"文件夹不存在:\n{d}")
            return
        regions = os.path.join(d, "regions.json")
        root.destroy()
        _open_editor(d, regions)

    bf = tk.Frame(root)
    bf.pack()
    tk.Button(bf, text="浏览...", command=browse, width=12).pack(side=tk.LEFT, padx=8)
    tk.Button(bf, text="开始标框", command=start, width=12).pack(side=tk.LEFT, padx=8)
    tk.Button(bf, text="设置", command=lambda: _show_settings(root, _load_last()), width=10).pack(side=tk.LEFT, padx=8)
    def open_help():
        # 不依赖 .md 文件关联:直接在程序内渲染帮助
        try:
            _show_help_window(root)
        except Exception as e:
            messagebox.showinfo('帮助', '打开帮助失败:%s\n\n帮助文件位置:%s' % (e, _help_file()))

    tk.Button(bf, text="帮助", command=open_help, width=8).pack(side=tk.LEFT, padx=8)
    root.bind("<Return>", lambda e: start())
    # 引擎检测 + 帮助
    eng = _engine_status()
    missing = [x[0] for x in eng if not x[1]]
    sf = tk.Frame(root)
    sf.pack(pady=(10, 0))
    if missing:
        tk.Label(sf, text="⚠ 引擎缺失: " + "、".join(missing[:3]) + ("…" if len(missing) > 3 else ""),
                 fg="#cc0000", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
    else:
        tk.Label(sf, text="✅ 引擎齐全(OCR / GPU去字 / 韩文)",
                 fg="#2a7a2a", font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
    tk.Button(sf, text="引擎帮助", command=lambda: _show_engine_help(root, eng)).pack(side=tk.LEFT, padx=(10, 0))
    # 嵌字工作区提示(嵌字报告/对话汇报用;在网页端设置里配置,双端共享)
    _ui = _load_ui_cfg()
    _ws = str(_ui.get('workspaceDir') or '').strip()
    if not _ws or not os.path.isdir(_ws):
        tk.Label(root, text='⚠ 嵌字工作区未就绪:网页端「设置 → 嵌字工作区」指定目录;确认嵌字时会自动创建',
                 fg='#cc7a00', font=('Microsoft YaHei', 9)).pack(pady=(2, 0))
    # 版本检测:每天首次启动自动查一次 + 手动按钮
    vf2 = tk.Frame(root)
    vf2.pack(pady=(4, 0))
    _vlab = tk.Label(vf2, text='版本 ' + APP_VERSION, fg='#666',
                     font=('Microsoft YaHei', 8))
    _vlab.pack(side=tk.LEFT)

    def _ver_done(res):
        try:
            if res.get('ok'):
                stable = str(res.get('stable') or res.get('latest') or '')
                beta = str(res.get('beta') or res.get('latest') or '')
                cur = str(res.get('current') or '')
                if res.get('hasStableUpdate'):
                    _vlab.config(text='版本 %s · 稳定版 v%s 可更新 ✅(测试版 v%s 可选)' % (cur, stable, beta), fg='#cc7a00')
                elif res.get('hasBetaUpdate'):
                    _vlab.config(text='版本 %s · 稳定版已最新,测试版 v%s 可选' % (cur, beta), fg='#7a7a7a')
                else:
                    _vlab.config(text='版本 %s · 已是最新' % APP_VERSION, fg='#2a7a2a')
            else:
                _vlab.config(text='版本 %s · 检测失败(可手动再试)' % APP_VERSION, fg='#888')
        except Exception:
            pass

    def _ver_check(force=False):
        import threading

        def w():
            r2 = _version_check(force=force)
            try:
                root.after(0, lambda: _ver_done(r2))
            except Exception:
                pass
        threading.Thread(target=w, daemon=True).start()

    def _dl_update(channel):
        """下载稳定版/测试版安装包到工作区 dist/(或 ~/.manga-workflow/updates/)。"""
        import urllib.request as _u
        def w():
            try:
                req = _u.Request(
                    'https://api.github.com/repos/YiDaWuYi/dsh-manga-workflow/releases?per_page=10',
                    headers={'User-Agent': 'dsh-manga-update', 'Accept': 'application/vnd.github+json'})
                with _u.urlopen(req, timeout=10) as r:
                    arr = json.loads(r.read().decode('utf-8', 'replace'))
                rels = [x for x in (arr if isinstance(arr, list) else [])
                        if x and not x.get('draft') and not x.get('prerelease')]
                rels.sort(key=lambda x: _vv(x.get('tag_name')), reverse=True)
                if not rels:
                    raise RuntimeError('没有可用发布')
                rel = rels[0] if channel == 'beta' else (rels[1] if len(rels) > 1 else rels[0])
                ver = str(rel.get('tag_name') or '').lstrip('Vv')
                asset = next((a for a in rel.get('assets') or [] if str(a.get('name', '')).endswith('.tgz')), None)
                if not asset:
                    raise RuntimeError('该版本没有安装包')
                ui = _load_tool_ui()
                ws = str(ui.get('workspaceDir') or '').strip()
                if not ws:
                    ws = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'dist')
                dest_dir = os.path.join(ws, 'dist')
                os.makedirs(dest_dir, exist_ok=True)
                dest = os.path.join(dest_dir, asset['name'])
                with _u.urlopen(_u.Request(asset['browser_download_url'],
                                           headers={'User-Agent': 'dsh-manga-update'}), timeout=120) as rr:
                    open(dest, 'wb').write(rr.read())
                msg = '已下载%s v%s\n\n%s\n\n在插件管理里「移除 → 安装」该文件即可更新。' % (
                    '测试版' if channel == 'beta' else '稳定版', ver, dest)
                root.after(0, lambda: messagebox.showinfo('下载完成', msg))
            except Exception as e:
                err = str(e)
                root.after(0, lambda: messagebox.showerror('下载失败', err))
        import threading
        threading.Thread(target=w, daemon=True).start()

    def _vv(x):
        try:
            return tuple(int(p) for p in str(x).lstrip('Vv').split('.'))
        except Exception:
            return (0,)

    tk.Button(vf2, text='检查更新', command=lambda: _ver_check(True),
              font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(8, 0))
    tk.Button(vf2, text='更新稳定版', command=lambda: _dl_update('stable'),
              font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(4, 0))
    tk.Button(vf2, text='更新测试版', command=lambda: _dl_update('beta'),
              font=('Microsoft YaHei', 8)).pack(side=tk.LEFT, padx=(4, 0))
    root.after(500, lambda: _ver_check(False))

    # 视觉引擎(识图)状态 + 配置入口:让 AI 看图必须先配好
    vf = tk.Frame(root)
    vf.pack(pady=(8, 0))
    _v = _load_settings()
    _v_ok = bool(_v.get('apiKey'))
    tk.Label(vf, text=('✅ 视觉引擎:' + str(_v.get('model') or '')) if _v_ok else '⚠ 识图需配置视觉引擎',
             fg='#2a7a2a' if _v_ok else '#cc0000',
             font=("Microsoft YaHei", 9)).pack(side=tk.LEFT)
    tk.Button(vf, text="视觉设置", command=lambda: _show_settings(root, _load_last())).pack(side=tk.LEFT, padx=(8, 0))
    tk.Label(root, text="免费可用:智谱 GLM-4V-Flash · 硅基流动 Qwen2.5-VL · Gemini 2.0 Flash(详见「帮助」)",
             fg="#888", font=("Microsoft YaHei", 8)).pack(pady=(2, 0))
    # 底部页脚:AI 生成声明 + 署名(小字灰色,固定在窗口最底部)
    tk.Label(root, text=APP_VERSION + " · 本软件完全由 AI(DeepSeek Harness Agent)生成与编写。作者:YiDaWuYi",
             fg="#999999", font=("Microsoft YaHei", 8)).pack(side=tk.BOTTOM, pady=(0, 10))
    hint = "支持拖拽" if has_dnd else "提示:标完框点「自动识别」可本地 OCR,双击框可改原文"
    tk.Label(root, text=hint, font=("Microsoft YaHei", 9), fg="#888").pack(side=tk.BOTTOM, pady=(0, 4))
    root.mainloop()


def main():
    if len(sys.argv) >= 2 and os.path.isdir(sys.argv[1]):
        src = sys.argv[1]
        # 项目库模式:宿主(网页端「标框」按钮)会传 MANGA_DATA_DIR,数据放在工作区项目目录,
        # 源目录保持只读。直接双击运行时没有该变量,退回旧行为(数据放书里)。
        data_dir = os.environ.get('MANGA_DATA_DIR') or src
        regions = sys.argv[2] if len(sys.argv) > 2 else os.path.join(data_dir, "regions.json")
        _open_editor(src, regions)
    else:
        show_home()

if __name__ == "__main__":
    main()
