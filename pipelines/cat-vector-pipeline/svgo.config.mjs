export default {
  multipass: true,
  plugins: [
    {
      name: "preset-default",
      params: {
        overrides: {
          cleanupIds: false,
          mergePaths: false,
          removeUnknownsAndDefaults: {
            defaultAttrs: false,
          },
          convertPathData: {
            floatPrecision: 2,
            transformPrecision: 2,
            makeArcs: false,
          },
          cleanupNumericValues: {
            floatPrecision: 2,
          },
        },
      },
    },
  ],
};
