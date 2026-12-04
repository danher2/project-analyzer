const webpack = require("webpack");
module.exports = {
  devServer: {
    port: 3000,
    proxy: {
      "/events/api": { target: "https://events-api.review.acme.internal", changeOrigin: true },
      "/auth": { target: "https://auth.review.acme.internal" }
    }
  },
  plugins: [new webpack.DefinePlugin({ "process.env.API_BASE": JSON.stringify(process.env.API_BASE || "/events/api") })]
};
