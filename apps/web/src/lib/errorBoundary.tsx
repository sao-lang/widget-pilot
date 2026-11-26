/**
 * M12 底座：错误边界（单卡/页面错误隔离；widget:error 不拖垮宿主 §6.7）。
 */
import { Component, type ErrorInfo, type ReactNode } from "react";

interface Props {
  children: ReactNode;
  /** 局部错误占位（缺省用内置文案）。 */
  fallback?: (error: Error) => ReactNode;
}

interface State {
  error: Error | null;
}

/** React 类组件错误边界（函数组件无法实现；局部错误隔离唯一手段）。 */
export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // 埋点带 traceId 由业务层负责；此处仅 console 留痕（Sentry 接入点）
    console.error("[ErrorBoundary]", error, info.componentStack);
  }

  render(): ReactNode {
    const { error } = this.state;
    if (error !== null) {
      if (this.props.fallback !== undefined) return this.props.fallback(error);
      return <div className="wp-error-boundary">组件异常：{error.message}</div>;
    }
    return this.props.children;
  }
}
