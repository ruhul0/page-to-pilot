/** @type {import('next').NextConfig} */
const nextConfig = {
  output: "standalone",
  poweredByHeader: false,
  async rewrites() {
    const api = "http://studio-api:8787";
    return {
      beforeFiles: [
        { source: "/api/:path*", destination: api + "/api/:path*" },
        { source: "/media/:path*", destination: api + "/media/:path*" },
        { source: "/cover/:path*", destination: api + "/cover/:path*" },
        { source: "/oauth/:path*", destination: api + "/oauth/:path*" },
        { source: "/login", destination: api + "/login" },
        { source: "/studio.js", destination: api + "/studio.js" },
        { source: "/platform.js", destination: api + "/platform.js" },
        { source: "/studio.css", destination: api + "/studio.css" }
      ],
      afterFiles: [],
      fallback: []
    };
  }
};

export default nextConfig;
