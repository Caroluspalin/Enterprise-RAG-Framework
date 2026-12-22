import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Tell Turbopack where the project root is so it doesn't get confused by
  // a package-lock.json that exists in a parent directory.
  turbopack: {
    root: __dirname,
  },
  // Disable the dev-mode indicator ("N" badge) so it does not overlap the
  // chat input inside the embeddable widget iframe.
  devIndicators: false,
};

export default nextConfig;
