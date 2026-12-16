import React, { useMemo, useState } from "react";
import {
  columnFilteringFeature,
  createFilteredRowModel,
  createSortedRowModel,
  filterFns,
  globalFilteringFeature,
  rowSortingFeature,
  sortFns,
  tableFeatures,
  useTable,
  type ColumnDef,
  type SortingState,
} from "@tanstack/react-table";
import { ArrowDown, ArrowUp, ArrowUpDown, Check, Copy, Search } from "lucide-react";
import { copyToClipboard } from "../../platform/adapter";

export type TableCellAlign = "left" | "center" | "right" | null;

export interface LazyDataTableBlockProps {
  headers: string[];
  rows: (string | number | boolean | null | undefined)[][];
  alignments?: TableCellAlign[];
  title?: string;
  renderHeader?: (raw: string, colIdx: number) => React.ReactNode;
  renderCell?: (raw: string, colIdx: number, rowIdx: number) => React.ReactNode;
}

interface RowRecord {
  __rowIdx: number;
  cells: string[];
}

const features = tableFeatures({
  columnFilteringFeature,
  rowSortingFeature,
  globalFilteringFeature,
  sortedRowModel: createSortedRowModel(),
  filteredRowModel: createFilteredRowModel(),
  sortFns,
  filterFns,
});

function escapeCsvCell(val: string): string {
  const s = String(val ?? "");
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`;
  }
  return s;
}

export const LazyDataTableBlock: React.FC<LazyDataTableBlockProps> = ({
  headers,
  rows,
  alignments = [],
  title,
  renderHeader,
  renderCell,
}) => {
  const [sorting, setSorting] = useState<SortingState>([]);
  const [globalFilter, setGlobalFilter] = useState("");
  const [copiedCsv, setCopiedCsv] = useState(false);

  const data = useMemo<RowRecord[]>(
    () =>
      rows.map((r, rIdx) => ({
        __rowIdx: rIdx,
        cells: headers.map((_, cIdx) => {
          const val = r[cIdx];
          return val === null || val === undefined ? "" : String(val);
        }),
      })),
    [rows, headers],
  );

  const columns = useMemo<ColumnDef<typeof features, RowRecord, unknown>[]>(
    () =>
      headers.map((headerText, colIdx) => ({
        id: `col_${colIdx}`,
        accessorFn: (row) => row.cells[colIdx] ?? "",
        header: () => (renderHeader ? renderHeader(headerText, colIdx) : headerText),
        cell: (ctx) => {
          const val = String(ctx.getValue() ?? "");
          return renderCell ? renderCell(val, colIdx, ctx.row.original.__rowIdx) : val;
        },
      })),
    [headers, renderHeader, renderCell],
  );

  const table = useTable(
    {
      features,
      data,
      columns,
      state: {
        sorting,
        globalFilter,
      },
      onSortingChange: setSorting,
      onGlobalFilterChange: setGlobalFilter,
    },
    (state) => ({
      sorting: state.sorting,
      globalFilter: state.globalFilter,
    }),
  );

  const rowModel = table.getRowModel();
  const visibleRows = rowModel.rows;

  const handleCopyCsv = () => {
    const csvLines = [
      headers.map(escapeCsvCell).join(","),
      ...visibleRows.map((row) => row.original.cells.map(escapeCsvCell).join(",")),
    ];
    void copyToClipboard(csvLines.join("\n")).then((ok) => {
      if (ok) {
        setCopiedCsv(true);
        setTimeout(() => setCopiedCsv(false), 1500);
      }
    });
  };

  const alignClass = (a: TableCellAlign) =>
    a === "center" ? "text-center" : a === "right" ? "text-right" : "text-left";

  return (
    <div className="overflow-hidden rounded-xl border border-[var(--border-default)] bg-[var(--bg-surface)]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] bg-[var(--bg-subtle)] px-3 py-1.5 text-[11px]">
        <div className="flex items-center gap-2">
          {title && <span className="font-semibold text-[var(--ink-primary)]">{title}</span>}
          <span className="font-mono text-[var(--ink-muted)]">
            {globalFilter
              ? `匹配 ${visibleRows.length} / ${data.length} 行`
              : `${data.length} 行 × ${headers.length} 列`}
          </span>
        </div>
        <div className="flex items-center gap-2">
          {data.length >= 2 && (
            <label className="relative flex items-center">
              <Search className="pointer-events-none absolute left-2 h-3 w-3 text-[var(--ink-muted)]" />
              <input
                type="search"
                value={globalFilter}
                onChange={(e) => setGlobalFilter(e.target.value)}
                placeholder="筛选表格..."
                aria-label="筛选表格"
                className="h-6 w-32 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] pr-2 pl-6 text-[11px] text-[var(--ink-primary)] placeholder:text-[var(--ink-muted)] focus:border-[var(--accent)] focus:outline-none sm:w-40"
              />
            </label>
          )}
          <button
            type="button"
            onClick={handleCopyCsv}
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-default)] bg-[var(--bg-surface)] px-2 py-0.5 text-[10.5px] font-medium text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
          >
            {copiedCsv ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
            <span>{copiedCsv ? "已复制 CSV" : "复制 CSV"}</span>
          </button>
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full border-collapse text-xs">
          <thead className="bg-[var(--bg-muted)]/70">
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id}>
                {hg.headers.map((header, hIdx) => {
                  const sorted = header.column.getIsSorted();
                  return (
                    <th
                      key={header.id}
                      className={`border-b border-[var(--border-default)] px-3 py-2 font-semibold text-[var(--ink-primary)] ${alignClass(
                        alignments[hIdx] ?? null,
                      )}`}
                    >
                      <button
                        type="button"
                        onClick={header.column.getToggleSortingHandler()}
                        className="inline-flex items-center gap-1 text-left hover:text-[var(--accent)]"
                      >
                        <span>
                          <table.FlexRender header={header} />
                        </span>
                        {sorted === "asc" ? (
                          <ArrowUp className="h-3 w-3 shrink-0 text-[var(--accent)]" />
                        ) : sorted === "desc" ? (
                          <ArrowDown className="h-3 w-3 shrink-0 text-[var(--accent)]" />
                        ) : (
                          <ArrowUpDown className="h-3 w-3 shrink-0 opacity-35" />
                        )}
                      </button>
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody className="divide-y divide-[var(--border-subtle)]">
            {visibleRows.length === 0 ? (
              <tr>
                <td
                  colSpan={Math.max(1, headers.length)}
                  className="px-3 py-4 text-center text-xs text-[var(--ink-muted)]"
                >
                  无匹配数据行
                </td>
              </tr>
            ) : (
              visibleRows.map((row, rIdx) => (
                <tr key={row.id} className={rIdx % 2 === 1 ? "bg-[var(--bg-subtle)]/45" : ""}>
                  {row.getAllCells().map((cell, cIdx) => (
                    <td
                      key={cell.id}
                      className={`px-3 py-1.5 align-top break-words text-[var(--ink-secondary)] ${alignClass(
                        alignments[cIdx] ?? null,
                      )}`}
                    >
                      <table.FlexRender cell={cell} />
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};

export default LazyDataTableBlock;
