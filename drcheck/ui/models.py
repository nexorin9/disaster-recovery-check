# -*- coding: utf-8 -*-
"""核查项表的骨架数据与表格模型（task 3 骨架 + task 13 业务接线扩展）。

两层模型：

* :class:`CheckItemTableModel` —— 骨架基类：五列（手册条目号 / 核查项 /
  实测值 / 证据行 / 结论）+ 分页 + **结论分类筛选**。列序与列名是
  ``tests/ui/test_skeleton.py`` 锁住的口径，不得改动；
* :class:`ConfirmedCheckItemTableModel` —— task 13 接线用的派生类：
  在基类五列之后追加第 6 列「确认」（人工逐条勾选位）。基类 ``COLUMNS``
  保持五元组不变，勾选列经 ``columnCount`` / ``headerData`` / ``flags`` /
  ``data`` 覆写单独承载，骨架测试不受影响。

分页规则：核查项超过 200 行即分页，页大小 ``PAGE_SIZE`` 行，
页码与总数写在表格下方的分页行里（表格是本产品的主角，分页行不抢视觉权重）。
分页与筛选叠加：分页作用于**筛选后**的可见行。

勾选状态的落库（``store.set_check_confirmed``）由主窗口 / 控制器负责；
本模型只持有渲染集合并在切换时发出 :attr:`ConfirmedCheckItemTableModel.check_toggled`。
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal

# 表格模型把整行 CheckRow 原样带出去（选中行 → 抽屉取证据行）
ROW_ROLE = int(Qt.ItemDataRole.UserRole) + 1

PAGE_SIZE = 100
PAGINATION_THRESHOLD = 200

# 结论筛选的「全部」口径（与顶栏筛选下拉的首项一致）
FILTER_ALL = "全部"


@dataclass(frozen=True)
class CheckRow:
    """核查项表的一行：手册条目号 + 核查项 + 实测值 + 证据行 + 结论。

    ``check_item_id`` 是 task 13 接线新增字段（缺省空串）：骨架样例行没有
    核查项编号，勾选列对空编号行呈禁用态；真实批次行由控制器从状态库
    ``check_items`` 表带出，勾选确认 / 抽屉过滤 / 工单生成都以它为锚。
    """

    manual_item_no: str
    check_text: str
    observed_value: str
    evidence_line: str
    verdict: str
    check_item_id: str = ""


# 静态脱敏样例：结论覆盖六类，字段与 out/verdicts.csv 的列一一对应
SAMPLE_ROWS: list[CheckRow] = [
    CheckRow("HM-01", "切换后备用环境关键业务表数据须与生产环境同步，且新鲜度在允许延迟内", "2026-03-18 09:50:03", "HIS.dr.his_order_dtl.biz_ts@3", "达标"),
    CheckRow("HM-01", "切换后备用环境挂号索引表须同步完成", "2026-03-18 09:47:12", "HIS.dr.his_patient_idx.biz_ts@5", "达标"),
    CheckRow("HM-02", "切换后备用环境医保结算清单须完整，行数缺口不得超过阈值", "850", "INSURANCE.dr.med_ins_settle_dtl.*@851", "不达标"),
    CheckRow("HM-02", "切换后医保结算清单金额合计须与生产环境勾稽一致", "—", "INSURANCE.dr.med_ins_settle_dtl.*@851", "待补证据"),
    CheckRow("HM-03", "切换后医保前置机须与医保信息系统保持有效对接，回执可查且逐字段校验", "—", "INSURANCE.dr.医保前置机回执𬭸表.<未登记列>@4", "待补证据"),
    CheckRow("HM-04", "切换演练须在演练方案给定的允许延迟内完成数据搬运", "—", "DRCHECK.dr.his_order_dtl.biz_ts@3", "阈值未配置"),
    CheckRow("HM-05", "本批次仅核对 HIS 域，财务域不在本次演练范围", "—", "—", "不适用"),
    CheckRow("HM-06", "备用环境写入链路须在切换后保持只读", "—", "—", "未核验"),
    CheckRow("HM-07", "切换后 HIS 与医保前置机之间的数据传送须及时且完整", "2026-03-18 09:41:55", "INSURANCE.dr.med_ins_settle_dtl.biz_ts@2", "达标"),
    CheckRow("HM-08", "切换后备用环境的科室、床位等基础字典须同步", "2026-03-18 09:38:20", "HIS.dr.his_patient_idx.biz_ts@1", "达标"),
    CheckRow("HM-09", "切换后备用环境的历史归档数据须可查且条数一致", "612", "DRCHECK.dr.his_order_dtl.*@613", "不达标"),
    CheckRow("HM-10", "切换演练过程须留可追溯的步骤记录", "—", "DRCHECK.dr.his_order_dtl.biz_ts@3", "待补证据"),
]


class CheckItemTableModel(QAbstractTableModel):
    """核查项表模型：分页 + 五列 + 结论分类筛选。"""

    COLUMNS = ("手册条目号", "核查项", "实测值", "证据行", "结论")
    COL_MANUAL_NO = 0
    COL_CHECK_TEXT = 1
    COL_OBSERVED = 2
    COL_EVIDENCE = 3
    COL_VERDICT = 4

    def __init__(self, rows=None, page_size: int = PAGE_SIZE, parent=None) -> None:
        super().__init__(parent)
        self._rows: list[CheckRow] = list(rows) if rows is not None else list(SAMPLE_ROWS)
        self._page_size = page_size
        self._page = 0
        self._filter = ""  # "" = 不筛选（全部）

    # ------------------------------------------------------------------ 分页

    @property
    def rows(self) -> list[CheckRow]:
        return list(self._rows)

    @property
    def page(self) -> int:
        return self._page

    @property
    def page_size(self) -> int:
        return self._page_size

    @property
    def page_count(self) -> int:
        if not self.visible_rows():
            return 1
        return max(1, (len(self.visible_rows()) + self._page_size - 1) // self._page_size)

    @property
    def needs_pagination(self) -> bool:
        """超过阈值行数才启用分页控件（小于阈值时翻页按钮禁用）。"""
        return len(self.visible_rows()) > PAGINATION_THRESHOLD

    def page_rows(self) -> list[CheckRow]:
        visible = self.visible_rows()
        start = self._page * self._page_size
        return visible[start : start + self._page_size]

    def page_label(self) -> str:
        return "第 {} / {} 页 · 共 {} 项".format(
            self._page + 1, self.page_count, len(self.visible_rows())
        )

    def set_page(self, page: int) -> None:
        target = max(0, min(int(page), self.page_count - 1))
        if target == self._page:
            return
        self.beginResetModel()
        self._page = target
        self.endResetModel()

    def set_rows(self, rows) -> None:
        """换一批数据（接线判定后由批次结果替换静态样例）。"""
        self.beginResetModel()
        self._rows = list(rows)
        self._page = 0
        self.endResetModel()

    # ------------------------------------------------------------ 结论筛选

    @property
    def verdict_filter(self) -> str:
        """当前结论筛选（"" / :data:`FILTER_ALL` = 全部）。"""
        return self._filter

    def set_verdict_filter(self, verdict: str) -> None:
        """按结论分类筛选（六类之一或 :data:`FILTER_ALL`）；筛选后回到第 1 页。"""
        normalized = "" if verdict in (None, "", FILTER_ALL) else str(verdict)
        if normalized == self._filter:
            return
        self.beginResetModel()
        self._filter = normalized
        self._page = 0
        self.endResetModel()

    def visible_rows(self) -> list[CheckRow]:
        """当前筛选下的可见行（分页与行计数都以它为准；``rows`` 仍是全量）。"""
        if not self._filter:
            return list(self._rows)
        return [row for row in self._rows if row.verdict == self._filter]

    # ------------------------------------------------------- QAbstractTableModel

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self.page_rows())

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self.COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.page_rows()[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return (
                row.manual_item_no,
                row.check_text,
                row.observed_value,
                row.evidence_line,
                row.verdict,
            )[index.column()]
        if role == ROW_ROLE:
            return row
        if role == Qt.ItemDataRole.ToolTipRole:
            return row.evidence_line
        return None

    def headerData(self, section: int, orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self.COLUMNS[section]
        return section + 1


class ConfirmedCheckItemTableModel(CheckItemTableModel):
    """核查项表模型 + 人工确认勾选列（task 13 桌面主屏接线）。

    勾选列固定在第 6 列（:attr:`COL_CONFIRM`，表头「确认」）：

    * 基类五列的列序 / 列名 / 数据口径**原样保留**（骨架测试锁定）；
    * 勾选状态以 ``check_item_id`` 为键持有；无编号的骨架样例行使勾选列
      呈禁用态（:meth:`flags` 不授予 ``ItemIsUserCheckable``）；
    * 切换入口唯一：:meth:`toggle_check`（鼠标 ``clicked`` 与空格键都走它），
      切换后发出 :attr:`check_toggled`，由主窗口落库
      ``store.set_check_confirmed`` 并刷新主按钮可用态；
    * :meth:`set_confirmed_ids` 是批次装载时的**静默初始化**（不发信号），
      确认位真源在状态库 ``check_items.confirmed``。
    """

    COL_CONFIRM = len(CheckItemTableModel.COLUMNS)  # 5
    CONFIRM_HEADER = "确认"

    #: 勾选切换信号：(check_item_id, 是否确认)。主窗口据此落库与刷新。
    check_toggled = Signal(str, bool)

    def __init__(self, rows=None, page_size: int = PAGE_SIZE, parent=None) -> None:
        super().__init__(rows, page_size, parent)
        self._confirmed: set[str] = set()

    # ------------------------------------------------------------ 确认位

    @property
    def confirmed_ids(self) -> set[str]:
        """当前已勾选确认的核查项编号集合（副本）。"""
        return set(self._confirmed)

    def is_confirmed(self, check_item_id: str) -> bool:
        return str(check_item_id or "") in self._confirmed

    def set_confirmed_ids(self, ids) -> None:
        """批次装载时静默同步确认位（不发 :attr:`check_toggled`）。"""
        self._confirmed = {str(item).strip() for item in (ids or []) if str(item).strip()}
        self._refresh_confirm_column()

    def toggle_check(self, row: int) -> None:
        """切换视图第 ``row`` 行的勾选态（鼠标点击 / 空格键的唯一入口）。"""
        rows = self.page_rows()
        if not (0 <= row < len(rows)):
            return
        check_item_id = rows[row].check_item_id
        if not check_item_id:
            return  # 骨架样例行：勾选列禁用，不落库也不切换
        self.set_check_state(check_item_id, check_item_id not in self._confirmed)

    def set_check_state(self, check_item_id: str, checked: bool, *, emit: bool = True) -> None:
        """设置某核查项的勾选态；状态实际变化时才刷新与发信号。"""
        cid = str(check_item_id or "").strip()
        if not cid:
            return
        before = cid in self._confirmed
        if checked:
            self._confirmed.add(cid)
        else:
            self._confirmed.discard(cid)
        if before == checked:
            return
        self._refresh_confirm_column()
        if emit:
            self.check_toggled.emit(cid, checked)

    def _check_state_at(self, row: int):
        rows = self.page_rows()
        if not (0 <= row < len(rows)):
            return Qt.CheckState.Unchecked
        if rows[row].check_item_id and rows[row].check_item_id in self._confirmed:
            return Qt.CheckState.Checked
        return Qt.CheckState.Unchecked

    def _refresh_confirm_column(self) -> None:
        rows = self.page_rows()
        if rows:
            self.dataChanged.emit(
                self.index(0, self.COL_CONFIRM),
                self.index(len(rows) - 1, self.COL_CONFIRM),
                [Qt.ItemDataRole.CheckStateRole],
            )

    # ------------------------------------------------------- QAbstractTableModel

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self.COLUMNS) + 1

    def headerData(self, section: int, orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and section == self.COL_CONFIRM
        ):
            return self.CONFIRM_HEADER
        return super().headerData(section, orientation, role)

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == self.COL_CONFIRM:
            rows = self.page_rows()
            if 0 <= index.row() < len(rows) and rows[index.row()].check_item_id:
                base |= Qt.ItemFlag.ItemIsUserCheckable
        return base

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if index.column() != self.COL_CONFIRM:
            return super().data(index, role)
        if role == Qt.ItemDataRole.CheckStateRole:
            return self._check_state_at(index.row())
        if role == Qt.ItemDataRole.DisplayRole:
            return ""
        if role == ROW_ROLE:
            rows = self.page_rows()
            return rows[index.row()] if 0 <= index.row() < len(rows) else None
        if role == Qt.ItemDataRole.ToolTipRole:
            rows = self.page_rows()
            if 0 <= index.row() < len(rows) and rows[index.row()].check_item_id:
                return "人工勾选确认该条结论；只有已勾选确认的核查项才会外发整改工单"
            return "骨架样例行：没有核查项编号，不可勾选确认"
        return None

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole):
        if index.isValid() and index.column() == self.COL_CONFIRM:
            if role != Qt.ItemDataRole.CheckStateRole:
                return False
            rows = self.page_rows()
            if not (0 <= index.row() < len(rows)):
                return False
            check_item_id = rows[index.row()].check_item_id
            if not check_item_id:
                return False
            self.set_check_state(check_item_id, value == Qt.CheckState.Checked)
            return True
        return super().setData(index, value, role)