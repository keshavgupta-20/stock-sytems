import { Component } from "react";

// Catches a render error in one page, so the rest of the app (sidebar, navigation) stays
// usable instead of the whole window going white. Give it resetKey={location.key}: moving
// to another page clears the error.
export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { error: null, key: props.resetKey };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  static getDerivedStateFromProps(props, state) {
    if (props.resetKey !== state.key) return { error: null, key: props.resetKey };
    return null;
  }

  componentDidCatch(error, info) {
    console.error("Page render error:", error, info?.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="card pad stack" role="alert">
        <h2>This page hit an error</h2>
        <pre className="small neg" style={{ whiteSpace: "pre-wrap" }}>{String(error?.message || error)}</pre>
        <div><button onClick={() => window.location.reload()}>Reload page</button></div>
      </div>
    );
  }
}
