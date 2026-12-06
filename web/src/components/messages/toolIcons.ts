import {
  Bot,
  FileText,
  Globe,
  type LucideIcon,
  PenLine,
  Search,
  SearchCode,
  SquareCode,
  SquarePen,
  Terminal,
} from "lucide-react";

export const TOOL_ICON: Record<string, LucideIcon> = {
  python: SquareCode,
  search_tools: SearchCode,
  bash: Terminal,
  read: FileText,
  write: PenLine,
  edit: SquarePen,
  webfetch: Globe,
  websearch: Search,
  agent: Bot,
};
