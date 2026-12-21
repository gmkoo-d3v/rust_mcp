#![recursion_limit = "256"]

pub mod bridge;
pub mod config;
pub mod dispatch;
pub mod mcp;
pub mod platform;
pub mod png_ops;
pub mod postprocess;
pub mod schemas;
pub mod session;

#[cfg(test)]
mod tests {
    #[test]
    fn test_workspace_compiles() {
        assert_eq!(2 + 2, 4);
    }
}
